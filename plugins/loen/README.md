# LoEn Plugin

LoEn is the Loop Engineering plugin source bundled with icodex. It provides
Codex skills, hooks, agents, and templates for durable work loops that keep task
state in repository files instead of chat history.

## What LoEn Adds

- Skills named `loen:loop-start`, `loen:loop-run`, `loen:loop-plan`,
  `loen:loop-act`, `loen:loop-check`, `loen:loop-reflect`, `loen:loop-status`,
  `loen:loop-repair`, `loen:loop-research`, `loen:loop-review`, and
  `loen:loop-governance`.
- Hook scripts that can enforce active loop state, mutable/protected scope,
  role/tool policy, shell/network policy, and final evidence requirements.
- Role agent definitions and context capsules for planner, worker, verifier,
  reviewer, and researcher flows.
- Templates for durable loop artifacts under `docs/loen/<topic>/`.

## Skill Responsibilities

| Skill | Use it when | Responsibility |
|---|---|---|
| `loen:loop-start` | Starting or explicitly renewing a durable topic. | Adaptively develops and confirms goal/context, collects and confirms mode/subtype, integrates planning, records separate plan approval, then stops with `loen:loop-run <topic>`. |
| `loen:loop-run` | A checkpointed topic is ready for a launch decision. | Revalidates the contract, presents its final summary, records explicit human launch confirmation, repeats full preflight, then executes or refuses. |
| `loen:loop-plan` | An existing checkpointed topic needs a replacement plan. | Validates confirmed upstream state, resets plan and launch, writes a fresh `3_plan.md`, and requests fresh plan approval. It is not part of initial start. |
| `loen:loop-act` | The active plan has one next action. | Executes one bounded action, then records changed files, commands, and observations in `4_act.md`. |
| `loen:loop-check` | Code, docs, or configuration changed. | Runs planned checks and records exit codes, output summaries, and evidence references in `5_check.md`. |
| `loen:loop-reflect` | Check evidence exists and the loop needs a decision. | Decides keep, fix, revert, or handoff; writes `6_reflect.md` and, when complete, `7_result.md`. |
| `loen:loop-status` | You need the current state of one or more topics. | Reads artifacts, reports current stage, latest evidence, open decisions, and next action. |
| `loen:loop-repair` | Evidence shows a failing test, CI failure, regression, or broken behavior. | Captures failure context, narrows the repair surface, and routes back to planning or action. |
| `loen:loop-research` | The task is an experiment with a measurable question. | Records metrics, baseline, experiment step, check commands, observed results, and decision threshold. |
| `loen:loop-review` | Reviewing a diff, branch, or pull request. | Records review scope, findings, evidence, and final review disposition inside the topic artifacts. |
| `loen:loop-governance` | A topic represents a recurring check, audit, CI triage, eval drift check, or cost/latency comparison. | Records recurrence policy, automation attempts, human-review requirements, verifier evidence, and audit updates. |

## Runtime Enablement in icodex

Use the local `loop-start` skill for an explicit start or a named procedure.
The harness resolves native names such as `loen:loop-run` from the bundled resources.
It leaves global plugin registration disabled. Preserve the existing approval checkpoints.

With no active topic, ordinary sessions skip native handlers. On restart, icodex checks
the worktree's current policy. It never advances a stage automatically.
Set `ICODEX_LOEN_MODE` to select the level for an active loop.

| Mode | Behavior |
|---|---|
| Unset or `advisory` | Report violations without enforcing them. |
| `off` | Refuse a conflicting start or active loop. |
| `enforce` | Block stage, scope and evidence violations. |
| `strict` | Also require role and verifier separation checks. |

If selection is ambiguous, review the current pointer and topic policies before retrying.
Keep history intact. Collect evidence before closing the topic.
A refused final check leaves protection pending. Restore missing evidence or correct
the loop state before retrying Stop. Never clear pending records to bypass a check.

Example:

```bash
ICODEX_LOEN_MODE=advisory ./icodex.sh
```

## Working With a Loop

Start with `loen:loop-start` to create a topic directory:

```text
docs/loen/<topic>/
```

Guided path:

```text
loen:loop-start -> confirm goal/context -> select mode/subtype -> approve integrated plan -> loen:loop-run <topic> -> confirm launch -> repeated preflight -> result or handoff
```

`loop-start` never invokes the runner or offers an immediate launch. It stops
after plan approval with the exact continuation command `loen:loop-run <topic>`.
Standalone `loop-plan` is only for replanning an existing topic; it validates
the confirmed upstream checkpoints, invalidates plan and launch, and requires
fresh plan approval. Manual `loop-act`, `loop-check`, and `loop-reflect` remain
available for step-by-step operation.

Guided sequence:

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {'background': '#1e1e2e', 'primaryColor': '#313244', 'primaryTextColor': '#cdd6f4', 'primaryBorderColor': '#89b4fa', 'lineColor': '#888888', 'secondaryColor': '#181825', 'tertiaryColor': '#45475a'}}}%%
sequenceDiagram
    participant User as User
    participant Start as loen:loop-start
    participant Run as loen:loop-run
    participant Status as loen:loop-status
    participant Files as docs/loen/topic

    User->>Start: create or select durable topic
    Start->>User: adaptively develop goal and context
    Start->>User: confirm goal/context summary
    Start->>Files: record goal_context checkpoint and event
    Start->>User: explicitly choose delivery or governance
    alt governance
        Start->>User: choose report-only, auto-fix, or merge-release
        Start->>User: collect automation and release policy
    end
    Start->>Files: record mode checkpoint and event
    Start->>Files: write integrated 3_plan.md
    Start->>User: approve 3_plan.md
    Start->>Files: record plan checkpoint and event
    Start-->>User: loen:loop-run #60;topic#62;
    User->>Run: invoke continuation command
    Run->>Files: prelaunch validation
    Run->>User: present final contract summary and request launch
    User->>Run: explicitly confirm launch
    Run->>Files: record launch hashes and event
    Run->>Files: repeat full preflight, execute or refuse
    Run->>Files: write attempts, evidence, 4_act.md, 5_check.md, 6_reflect.md
    Run->>Files: write 7_result.md or handoff.md
    User->>Status: inspect current state
    Status-->>User: stage, evidence, next action
```

## How a Loop Reaches a Solution

The guided delivery loop is driven by `loop-start` and `loop-run`. Manual
`loop-plan`, `loop-act`, `loop-check`, and `loop-reflect` remain available when
you want each step exposed.

Each pass answers one question: did the last bounded action move the topic closer
to the objective with enough evidence to keep it?

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {'background': '#1e1e2e', 'primaryColor': '#313244', 'primaryTextColor': '#cdd6f4', 'primaryBorderColor': '#89b4fa', 'lineColor': '#888888', 'secondaryColor': '#181825', 'tertiaryColor': '#45475a'}}}%%
flowchart TD
    StartTopic["loen:loop-start creates docs/loen/&lt;topic&gt;/"] --> SharedArtifacts["Shared setup: loop.yaml, stage files, attempts.jsonl, evidence/, audit.html"]
    SharedArtifacts --> Develop["Adaptively develop and confirm goal/context"]
    Develop --> Branch{"Explicit mode?"}
    Branch -- "delivery" --> PlanApproval["Write and separately approve integrated 3_plan.md"]
    Branch -- "governance" --> StartSubtype{"Select governance subtype"}
    StartSubtype -- "report-only" --> PlanApproval
    StartSubtype -- "auto-fix" --> PlanApproval
    StartSubtype -- "merge-release" --> PlanApproval
    PlanApproval --> Stop["Stop: loen:loop-run &lt;topic&gt;"]
    Stop --> Prelaunch{"Prelaunch contract valid?"}
    Prelaunch -- "no" --> HandoffStep["handoff.md records preflight failure"]
    Prelaunch -- "yes" --> LaunchGate{"Final summary and explicit human launch?"}
    LaunchGate -- "no" --> Refused["Append refused event and stop"]
    LaunchGate -- "yes" --> Launch["Record launch hashes"]
    Launch --> RunPreflight{"Repeated full preflight passes?"}
    RunPreflight -- "no" --> HandoffStep

    subgraph delivery["Delivery pass"]
        PrepareStep["loop-run prepare state"]
        ActStep["loop-run act state writes 4_act.md"]
        CheckStep["loop-run check state writes 5_check.md and evidence/*"]
        ReflectStep{"loop-run reflect outcome"}
        ResultStep["7_result.md plus topic audit.html"]
        FixStep["Fix needs another bounded pass"]
    end

    subgraph governance["Governance pass"]
        GovStep["loop-run governance state"]
        GovSubtype{"Confirmed checkpoint subtype?"}
        ReportOnly["report-only records findings"]
        AutoFix["auto-fix changes usable mutable scope"]
        MergeRelease["merge-release checks universal launch and release_policy"]
        GovPolicy["Adds or updates loop.yaml governance owner, schedule, review rules"]
        GovAttempt["Required for run: attempts.jsonl automation record"]
        GovEvidence["Required for run: evidence/* verifier output"]
        GovAudit["Required for run: docs/loen/&lt;topic&gt;/audit.html"]
        GovReview{"Human review required?"}
        GovWait["Wait for owner review"]
    end

    RunPreflight -- "delivery" --> PrepareStep
    PrepareStep --> ActStep
    ActStep --> CheckStep
    CheckStep --> ReflectStep
    ReflectStep -- "keep and objective met" --> ResultStep
    ReflectStep -- "fix" --> FixStep
    FixStep --> PrepareStep
    ReflectStep -- "handoff" --> HandoffStep

    RunPreflight -- "governance" --> GovStep
    GovStep --> GovSubtype
    GovSubtype -- "report-only" --> ReportOnly
    GovSubtype -- "auto-fix" --> AutoFix
    GovSubtype -- "merge-release" --> MergeRelease
    ReportOnly --> GovPolicy
    AutoFix --> GovPolicy
    MergeRelease --> GovPolicy
    GovPolicy --> GovAttempt
    GovAttempt --> GovEvidence
    GovEvidence --> GovAudit
    GovAudit --> GovReview
    GovReview -- "yes" --> GovWait
    GovReview -- "no" --> ReflectStep

    Replan["Standalone loop-plan replans an existing topic"] -.-> PlanApproval
    ManualSkills["Manual loop-act, loop-check, and loop-reflect remain supported"] -.-> PrepareStep

    classDef decision fill:#f9e2af,color:#1e1e2e,stroke:#df8e1d
    classDef deliveryClass fill:#89b4fa,color:#1e1e2e,stroke:#74c7ec
    classDef governanceClass fill:#94e2d5,color:#1e1e2e,stroke:#179299
    classDef artifactClass fill:#a6e3a1,color:#1e1e2e,stroke:#40a02b
    class Branch,StartSubtype,Prelaunch,LaunchGate,RunPreflight,ReflectStep,GovSubtype,GovReview decision
    class Develop,PrepareStep,ActStep,CheckStep,FixStep,HandoffStep,Replan,ManualSkills deliveryClass
    class GovStep,ReportOnly,AutoFix,MergeRelease,GovPolicy,GovAttempt,GovEvidence,GovAudit,GovWait governanceClass
    class StartTopic,SharedArtifacts,PlanApproval,Stop,Refused,Launch,ResultStep artifactClass
```

1. Initial planning is integrated into `loop-start`. Standalone `loop-plan`
   replaces the plan only for an existing topic and resets plan and launch.
2. `loop-act` performs only that action and records what changed in `4_act.md`.
3. `loop-check` runs or inspects the planned checks and stores evidence in
   `5_check.md` plus `docs/loen/<topic>/evidence/`.
4. `loop-reflect` reads action and check evidence, then chooses one outcome:
   `keep`, `fix`, `revert`, or `handoff`.
5. If the outcome is `fix`, the next pass starts with a narrower plan based on
   the failed evidence.
6. If the outcome is `revert`, the next action restores the scoped change before
   another check.
7. If the outcome is `handoff`, the loop records why it cannot safely continue in
   `handoff.md`.
8. If the outcome is `keep` and the objective is satisfied, `loop-reflect` writes
   `7_result.md`; `audit.html` is regenerated for the topic.

The loop is complete only when the topic has a result and enough check evidence
to justify it. `loop-status` is read-only; it summarizes the current stage and
next action but does not advance the loop.

## Runner Contract

`loop.yaml` checkpoints hold current Runner authority. `attempts.jsonl` is append-only
history: checkpoint confirmation, invalidation, refusal, and execution events
remain auditable there, but old events never override current checkpoint state.
The `run:` block holds progress only, such as state and pass counters.

```yaml
checkpoints:
  goal_context:
    confirmed: true
    goal_hash: "<hash of 1_goal.md>"
    context_hash: "<hash of 2_context.md>"
  mode:
    confirmed: true
    mode: delivery
    subtype: null
  plan:
    confirmed: true
    plan_hash: "<hash of 3_plan.md>"
    policy_hash: "<hash of canonical policy>"
  launch:
    confirmed: false
    goal_hash: null
    context_hash: null
    plan_hash: null
    policy_hash: null
```

`policy_hash` is the first 16 hexadecimal characters of SHA-256 over canonical,
key-sorted JSON containing `mode`, `subtype`, `mutable_scope`,
`protected_scope`, `quality_gates`, `verifier`, `budget`, `stop_conditions`,
`handoff_conditions`, `rollback_policy`, `governance`, and `release_policy`.
Bare YAML null spellings remain semantic null values; quoted `"null"` remains a
string. Delivery normalizes a null subtype to its empty runtime subtype before
hashing. Preflight rejects duplicate canonical authority keys, including nested
verifier, budget, governance, release-policy, quality-gate, and checkpoint keys,
instead of accepting first- or last-value wins.

Checkpoints are ordered: `goal_context`, `mode`, `plan`, then `launch`. Mode is
an explicit `delivery` or `governance` choice; governance also requires an
explicit `report-only`, `auto-fix`, or `merge-release` subtype. No value is
inferred from wording, defaults, prior conversation, or historical events.

| Change | Invalidated checkpoints |
|---|---|
| `1_goal.md` or `2_context.md` content changes | `goal_context`, `mode`, `plan`, `launch` |
| Mode, subtype, or any authority-relevant scope or policy changes | `mode` when applicable, `plan`, `launch` |
| `3_plan.md` content changes or standalone replan begins | `plan`, `launch` |
| Any launch-bound hash changes | `launch` |

Invoking `loen:loop-run <topic>` is not launch confirmation. The runner first
validates all upstream checkpoints and policy, then presents the final contract
summary, including `policy_hash`. A plan policy mismatch is reported as a plan
policy hash mismatch and invalidates plan and launch. Only a separate explicit
human confirmation records `launch.confirmed` with current goal, context, plan,
and policy hashes. The runner separately refuses a launch policy hash mismatch,
then immediately repeats the full preflight against all four hashes and either
executes or refuses. This
universal launch checkpoint also applies to governance `merge-release`.

Confirmed checkpoint audit events carry the hashes that authorize their
decision: goal/context for `goal_context`, plan/policy for `plan`, and
goal/context/plan/policy for `launch`. These events remain history; Runner
authority comes from checkpoints and progress comes from `run:`.
Every checkpoint event also requires a real UTC RFC3339 timestamp in canonical
`YYYY-MM-DDTHH:MM:SS[.fraction]Z` form. Invalid writes are rejected before
`attempts.jsonl` changes, and malformed historical checkpoint events are omitted
from rendered checkpoint history.

`loop-run` refuses to continue when a checkpoint is missing, stale,
contradictory, or out of order; mutable scope or verifier is missing; budget is
empty; or rollback/recovery policy is incomplete.
Placeholder mutable scope values such as `none`, `null`, or an empty string are
treated as missing scope.

Legacy contracts without `checkpoints` are strictly invalid. There is no
migration, inferred approval, compatibility flag, or grandfathering. Renew the
topic through `loen:loop-start`; after plan approval continue with the exact
command `loen:loop-run <topic>`. For a stale plan on an otherwise valid existing
topic, run `loen:loop-plan <topic>`, approve the fresh plan, then run
`loen:loop-run <topic>`.

For governance `merge-release`, `release_policy:` must be complete before any
merge or release work:

```yaml
release_policy:
  target_branch: master
  merge_strategy: pr
  verifier_required: true
  evidence_required: true
  scope_limit: "Configured mutable scope only"
  recovery_policy: "Stop, record handoff, and leave branch inspectable."
```

`scope_limit` is a required release boundary, separate from the general
`mutable_scope` list. It records the release-specific limit the runner must obey
when applying merge/release automation.

The topic directory stores:

| Artifact | Purpose |
|---|---|
| `1_goal.md` | User request, objective, and success criterion for the loop. |
| `2_context.md` | Facts, relevant files, constraints, and evidence summaries. |
| `3_plan.md` | Bounded plan and verification commands for one loop pass. |
| `4_act.md` | Action evidence: changed files, commands, and observations. |
| `5_check.md` | Check results, exit codes, and verifier evidence references. |
| `6_reflect.md` | Decision to keep, fix, revert, or hand off. |
| `7_result.md` | Final outcome when the loop is complete. |
| `loop.yaml` | Machine-readable current authority: ordered checkpoints, scope, verifier, budget, stop rules, progress, and governance. |
| `attempts.jsonl` | Append-only attempt and checkpoint-event history; never current approval authority. |
| `evidence/` | Raw check output such as logs, JSON summaries, or verifier files. |
| `handoff.md` | Human handoff state when the loop cannot continue safely. |
| `audit.html` | Regenerated human-readable audit view for this topic at `docs/loen/<topic>/audit.html`. |

Use `loen:loop-status` to inspect current state. Use standalone
`loen:loop-plan <topic>` only to replan an existing checkpointed topic. Manual
`loop-act`, `loop-check`, and `loop-reflect` remain available for a bounded pass.

## Minimal Example

Request:

```text
Use LoEn to fix the failing proxy test.
```

Expected first pass:

```text
loen:loop-start creates docs/loen/fix-proxy-test/
choose delivery
approve 3_plan.md
loen:loop-run fix-proxy-test
explicitly confirm launch after the final contract summary
runner writes 7_result.md or handoff.md
```

If `ICODEX_LOEN_MODE=enforce`, edits outside the active topic's configured mutable
scope or a final answer without check evidence can be blocked by hooks. Without an
active topic, ordinary session edits pass through.

## Automation Governance

Use `loen:loop-governance` for recurring or scheduled topics such as CI triage,
dependency audits, eval drift checks, and cost or latency comparisons. It adds
policy around a loop; it does not replace the normal plan, act, check, and
reflect pass.

Governance topics still write ordinary LoEn artifacts under
`docs/loen/<topic>/`, append automation attempts to `attempts.jsonl`, store
verifier output under `evidence/`, and regenerate
`docs/loen/<topic>/audit.html`.

It is no longer true that `loop-governance` can run immediately after
`loop-start`. It adds or updates the `governance:` section inside `loop.yaml`,
but governance execution still requires the universal `loop-run` launch
checkpoint. Plan approval or runner invocation alone never authorizes a
governance run. Each governance run requires these artifacts before it can be
treated as recorded:

| Required artifact | Purpose |
|---|---|
| `loop.yaml` `governance:` | Governance policy added to the shared topic contract: owner, schedule, review rules, alert conditions, and safe automation defaults. |
| `attempts.jsonl` | Append-only automation run record with status, summary, evidence path, and review flags. |
| `evidence/` | Verifier output for the scheduled or recurring run. |
| `audit.html` | Topic-scoped audit regenerated at `docs/loen/<topic>/audit.html`. |

Automation is advisory in this plugin source. The default remains no
auto-merge. The `merge-release` subtype may enable
`governance.auto_merge: true` only with confirmed mode policy, the universal
explicit launch checkpoint, repeated preflight, and a complete `release_policy:`
including `scope_limit`; external branch rules, host
approval prompts, and repository safety gates still apply. Automation must not
perform destructive operations, edit protected scope, or complete first runs
without the human-review requirements recorded in `loop.yaml`.

## Vendoring for Codex

Edit plugin source in this directory. To regenerate the committed Codex cache
used by icodex launch wiring, run:

```bash
./scripts/vendor-loen.sh
```

The script copies this source tree into:

```text
.codex-isolated/plugins/cache/ikeniborn/loen/<version>/
```

It validates required assets and strips generated files such as `__pycache__`
and `*.pyc`.

## Boundaries

LoEn is self-contained and does not depend on other workflow plugins. Loop
artifacts remain authoritative for loop execution under `docs/loen/<topic>/`.
Before a loop starts, the parent resolves or creates the shared
`reference/tasks/<topic>` page, then mirrors material lifecycle evidence there.
Hooks remain MCP-free. The LoEn lifecycle is complete on its own; cross-workflow
validation is opt-in for separate work. Auto-merge stays disabled by default;
only approved
`merge-release` policy may set `governance.auto_merge: true`. LoEn does not
rewrite protected files or bypass `LOEN_MODE`.

Plugin internals are documented in `plugins/loen/docs/architecture.md`.

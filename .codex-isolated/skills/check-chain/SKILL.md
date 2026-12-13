---
name: check-chain
description: Use to validate the IDD→SDD chain (intent → spec → plan → result). Triggers on "$check-chain", "check chain", and "validate intent/spec/plan/result"; this is the remediation the chain-gate hook points to. Runs the whole chain (sequential gate) with no argument, or a single stage with "$check-chain <stage>".
---

# check-chain — unified IDD→SDD chain validator

One skill, two run modes, four stage profiles over one shared core. Replaces the
former `check-intent`, `check-spec`, `check-plan`, `check-result` commands.

## Subagent Routing

Agent: `chain-auditor`

Use a subagent when phase scans, section-hash evidence, result diff reconciliation, or task-page readiness checks would pollute the main context with large intermediate output.

Stay in the main context for user confirmations, final verdict handling, frontmatter writes, the final result report, task-page and changelog writes, and downstream chain stop/go decisions.

Return summary:
- decision: `OK`, `needs_work`, or `uncertain`
- evidence: artifact paths, hashes, phases, findings, and matched diff paths
- risks: CRITICAL findings, stale hashes, missing artifacts, unresolved verdicts, or uncertainty
- next_action: the smallest main-context action required

Stop rule: any CRITICAL finding, hash mismatch uncertainty, missing artifact, or result reconciliation uncertainty halts downstream stages until the main context resolves it. Main context keeps task-page and changelog writes. It also keeps confirmations, final verdicts, frontmatter writes, report merges, and downstream chain stop/go decisions.

## Invocation & argument parsing

Codex skill form:

```
$check-chain                       → whole chain (sequential gate)
$check-chain <stage>               → that stage only      (stage ∈ intent|spec|plan|result)
$check-chain <stage> <path>        → that stage, explicit file
$check-chain <path>                → infer stage from the file's directory, single-stage
```

Parse `$ARGUMENTS`:
- First token in `intent|spec|plan|result` → the target stage.
- A token that is a path → the explicit artifact file.
- No stage and no path → whole-chain mode.
- A lone path with no stage → resolve the stage from the directory (`intents/`→intent,
  `specs/`→spec, `plans/`→plan). `result` is never inferred from a path (it shares
  `plans/` with `plan`); it must be named explicitly.

### Availability

When the current turn's `Available skills` catalog lists `check-chain`, this skill is
available through its catalog source locator. Do not use filesystem scans to decide whether this skill is available. Report it unavailable only when it is absent from the catalog or its listed source cannot be read.

## Shared core (applied by every stage)

### Canonical hashing (MANDATORY)

Run bash via the Bash tool; never recompute "in your head".
- **Body hash** (excludes frontmatter):
  ```bash
  awk 'BEGIN{fm=0} /^---$/{fm++; next} fm>=2{print}' <FILE> | sha256sum | cut -c1-16
  ```
- **Section hash** — the body from a `##`/`###` heading to the next heading of the same
  or higher level (exclusive), piped through `sha256sum | cut -c1-16`.
- If frontmatter is absent (`fm` < 2) — hash the whole file: `sha256sum <FILE> | cut -c1-16`.

### Step 0 — quick exit by state

If frontmatter has a `review:` block, `current_body_hash == review.<hash_key>` AND every
phase `status == passed` AND no finding with `severity == CRITICAL ∧ verdict == open`,
cached `intent`, `spec`, and `plan` still require durable task-page verification before
they can return. Before returning cached OK, the parent reads `reference/tasks/<topic>`;
verify the durable `TODO` stage is `OK` for the current stage and has the current body
hash, then verify its `Changelog` has a matching `gate` event with the current body hash.
Missing task page state is not a cache hit. Stale task page state is not a cache hit.
Only when both page checks match, output `OK (cached, hash match)` and finish; cached
intent/spec/plan checks do not append a duplicate gate event. Otherwise continue through
the normal stage flow and reconcile durable state after frontmatter persistence.

For `result`, require `result_check.verdict == OK` and a matching `plan_hash` for source
`plan` or `intent_hash` for source `intent`; missing `source` means `plan` for backward
compatibility. Cached result first verifies or replays durable final task-page state.
Before returning cached OK, the parent reads `reference/tasks/<topic>` and verifies final verification evidence for the current selected-source hash.
It verifies a matching `close` event with the current selected-source hash, lifecycle is `done`, spool is empty, and successful wiki write and `wiki_lint` evidence.
Absent final task-page state is not a cache hit. Stale final task-page state is not a cache hit. Pending spool state is not a cache hit; retain `completion-pending` and never report `done`.
For absent, stale, or pending state, execute normal result persistence/replay: write or replay final evidence, reconcile delivery in order, and append or acknowledge `close` only after confirmed write and lint. Otherwise continue.
The advisory `alignment` phase is not recomputed on a hash match — trust the previous run.

### Step 1 — scope resolution

Locate the stage artifact by: explicit path arg → by `<topic>` in the stage dir → the
most-recently-modified file in the stage dir. If not found, report
«Не найден <stage>. Укажи путь: `$check-chain <stage> path/to/file.md`» and stop.

### Step 2 — target confirmation & init state

Report «Буду проверять: `<путь>`. Верно?» and, after confirmation: read the frontmatter;
if there is no `review:` block, scaffold one for the stage's phase set; compute section
hashes; reset any finding whose `section_hash` changed to `verdict: open`; update the
stage hash + `last_run`; maintain the `chain:` block for downstream stages
(`spec` → `chain.intent`; `plan` → `chain.intent` + `chain.spec`; `intent` writes none).
Never edit the artifact body — only its frontmatter.

This is only target confirmation, not artifact approval. Do not ask the user to approve
an intent, spec, or plan before the stage has been checked and returned `OK`.

### Frontmatter contract (MANDATORY shape)

`chain-gate.py` reads this exact shape. `phases` is a **map keyed by phase name**
(never a list); `findings` is a list. Emit:

```yaml
---
review:
  <stage>_hash: <16-hex body hash>
  last_run: <YYYY-MM-DD>
  phases:
    structure: { status: passed }      # one key per phase; status ∈ passed|in_progress
    coverage:  { status: passed }
  findings:
    - id: F-001
      phase: structure
      severity: CRITICAL               # CRITICAL|WARNING|INFO
      section: "<heading>"
      section_hash: <16-hex>
      fragment: "<≤140-char quote or null>"
      text: "<what is wrong>"
      fix: "<how to fix>"
      verdict: open                    # open|accepted|wontfix|fixed
chain:
  intent: <path or null>               # spec adds chain.intent; plan adds intent+spec
  spec: <path or null>
workflow:                               # intent only, after user accepts continuation
  route: chain
  continuation: execute | full
---
```

`workflow` is not a review verdict. Main context writes it only after intent returns
`OK` and the user accepts the continuation recommendation. The intent body hash and
`review` cache remain unchanged because only frontmatter changes.

For the `result` stage the block is `result_check:` with `verdict: OK|needs_work`,
`source: intent|plan`, the matching `intent_hash` or `plan_hash`, and `last_run` (no
`phases`/`findings`).

### Step 3 — phase execution & finding-handling

Phases run strictly sequentially; phase N+1 starts only when phase N has no CRITICAL with
`verdict: open`. For each phase apply its **closed checklist** (do NOT extend) to the
body. For each finding: dedupe by `section + text + section_hash`; otherwise create
`id: F-NNN` (monotonic), `phase`, `severity`, `section`, `section_hash`, `fragment`
(≤140-char quote, `null` for structural), `text`, `fix`, `verdict: open`, `verdict_at: null`.
Write the updated frontmatter and report the phase. For routine fixable findings, fix the English source instead of asking the user for a verdict, then rerun the same stage.
Request user verdicts only when a real fork remains or a finding cannot be safely fixed
from the current source material; CRITICAL forks require `accepted|wontfix|fixed`,
WARNING forks are desirable, INFO forks are optional. All CRITICAL findings closed or
fixed → `phase.status = passed`; else `in_progress`, stop and ask for the source fix,
rerun, or the specific fork clarification.

Review may recurse for every stage: finding -> fix the English source artifact ->
rerun the same `check-chain <stage>` -> print a fresh Russian summary. Plan review may recurse: finding -> fix the English source artifact -> rerun `check-chain plan` -> print a fresh Russian summary. Ask the user only when a real fork remains:
contradictory artifacts, disputed scope, an unresolvable human decision, or a
trade-off that cannot be decided from the current source material.

### Step 4 — final verdict

Apply the Step 0 exit criterion: `OK` or «требует доработки: <N> critical open, <M> warning open».

Human approval is requested only after this stage returns `OK`. If the verdict is not
OK, fix the markdown source first, rerun this same stage, and keep the artifact
unapproved.

### Step 4A — docs and wiki consistency

Every stage must check whether its verdict changes documented behavior, architecture,
workflow, command semantics, approval rules, or user-facing report output. If yes,
update the repository docs that describe the change before final approval. When the
iwiki MCP server has a bound domain for this project, update the relevant wiki page
through the relevant page or section mutation tool, then run
`wiki_lint`. Broken refs, stale pages for changed sources, or wiki text that contradicts
the checked artifact keep the stage at `needs_work`.

On PostgreSQL storage, read the current page revision immediately before each task-page or documentation mutation and pass it as `expected_revision`; use `expected_section_hash` for one-section edits when available. A failed CAS changes nothing: re-read after `conflict` or `section_conflict`, preserve concurrent content, rebuild the bounded update, and retry once. Never treat Git-only `wiki_sync` as remote publication; a successful hosted write is already durable.

For `intent`, `spec`, and `plan`, documentation evidence is recorded in the validation
summary and frontmatter findings only; do not generate a stage HTML report. For
`result`, include documentation evidence in the terminal result summary and, when the
user asks for an HTML report, in the optional final chain HTML report: changed docs/wiki
pages, unchanged-with-rationale docs, and the `wiki_lint` result when iwiki is bound.

### Step 4B — Russian terminal review summaries

For `intent`, `spec`, and `plan`, print a Russian terminal review summary after the stage verdict is known, including docs/wiki consistency. The summary is the user-facing review surface before implementation; it does not replace the English markdown artifact and does not create HTML.

English markdown artifacts remain the source of truth for the IDD -> SDD chain. If the user requests changes, fix the English markdown source first, rerun the relevant `check-chain <stage>`, and print a fresh Russian summary.

The Russian summary is not machine-readable gate state, is not written into frontmatter, and is not consumed by downstream automation. It is explanatory terminal output only.

#### `OK` summary

When the stage returns `OK` after docs/wiki consistency, print an approval-oriented summary with these Russian sections:

1. `Что проверено` — stage key, artifact path, verdict, and linked artifacts.
2. `Что означает документ` — concise explanation of the artifact meaning.
3. `Покрытие и связи` — how the artifact covers upstream outcomes, requirements, or plan steps.
4. `Риски и ограничения` — approval-relevant constraints, hard limits, human checkpoints, and known risks.
5. `Что нужно подтвердить` — the exact approval question for the user.
6. `Source anchors` — paths, section names, finding IDs, hashes, or short fragments that make the summary traceable.

The `OK` summary includes `Что нужно подтвердить` because approval is allowed only after the stage passes.

#### `needs_work` summary

When the stage returns `needs_work`, print a blocker-oriented summary with these Russian sections:

1. `Что проверено` — stage key and artifact path.
2. `Почему этап не прошёл` — open CRITICAL findings and important WARNING findings in Russian.
3. `Что исправить` — concrete source changes needed before rerun.
4. `Source anchors` — finding IDs, paths, section names, hashes, or short fragments.

The `needs_work` summary must not ask the user to approve the stage.

#### Summary language and anchors

All explanatory terminal-review text is Russian. Technical terms may remain untranslated when translation would reduce precision: paths, function names, code identifiers, stage keys, hash keys, finding IDs, and short source fragments.

Do not invent requirements, risks, decisions, dependencies, acceptance criteria, or scope in the summary. Every summary statement must be anchored in the current artifact body, linked chain artifacts, frontmatter review state, result evidence when applicable, or conversation context available to the stage.

Do not use external translation services or runtime network calls. The summary is written by the agent from the checked source material.

The `intent`, `spec`, and `plan` summaries do not invoke `html-report`; only the `result` stage may offer to generate or refresh the chain HTML report.

#### Stage-specific summary focus

- `intent`: objective, desired outcomes, health metrics, hard constraints, autonomy zones, stop rules, and what the user approves before design work proceeds.
- `spec`: implementation direction, requirements, acceptance criteria, component and boundary decisions, risks, mitigations, and coverage of linked intent outcomes when available.
- `result`: no separate terminal approval summary is required for artifact approval; the result closeout is the terminal verdict plus an optional final Russian HTML report when the user requests it.

##### `spec` design review summary

The `spec` stage must challenge the design for errors, completeness, requirement coverage, acceptance criteria, risks, mitigations, and human checkpoints.

For `OK`, the Russian terminal summary must include:

1. `Что проверено` — spec path, linked intent, verdict, and reviewed phase list.
2. `Найденные ошибки и спорные места` — blocking findings found during this run or a clear statement that no blocking errors remain.
3. `Что исправлено или доработано` — source-level corrections already made in the review loop, or `ничего не требовалось` when no correction was needed.
4. `Что будет спроектировано` — expected design decisions, requirements, component boundaries, or workflow changes from the spec, without claiming implementation exists.
5. `Какие требования будут закрыты` — user tasks, intent outcomes, or requirements covered by the spec.
6. `Критерии приёмки` — acceptance criteria, DoD, or evidence that will later prove the design is implementable.
7. `Оставшиеся решения пользователя` — human checkpoints that remain before planning, or `нет`.
8. `Source anchors` — requirement IDs, section names, finding IDs, hashes, and short fragments.

For `needs_work`, the Russian terminal summary must include:

1. `Что проверено` — spec path, linked intent, and reviewed phases.
2. `Найденные ошибки и спорные места` — open CRITICAL findings and important WARNING findings.
3. `Что ещё нужно доработать` — concrete English-source edits required before rerun.
4. `Каких требований или критериев не хватает` — missing or unsupported requirements, acceptance criteria, risks, mitigations, boundaries, or intent coverage.
5. `Где нужен пользователь` — exact unresolved fork or clarification, only when the checker cannot decide safely from sources.
6. `Source anchors` — finding IDs, requirement IDs, section names, hashes, and short fragments.

During `spec`, describe design intent and acceptance criteria only; actual implementation evidence belongs to `result`.

##### `plan` skeptical review summary

The `plan` stage must challenge the plan for errors, completeness, expected outputs, solved problems, verification evidence, and human checkpoints.

For `OK`, the Russian terminal summary must include:

1. `Что проверено` — plan path, linked spec/intent, verdict, and reviewed phase list.
2. `Найденные ошибки и спорные места` — blocking findings found during this run or a clear statement that no blocking errors remain.
3. `Что исправлено или доработано` — source-level corrections already made in the review loop, or `ничего не требовалось` when no correction was needed.
4. `Что будет реализовано` — expected implementation outputs from the plan steps, without claiming they already exist.
5. `Какие проблемы будут закрыты` — user problems, intent outcomes, or spec requirements covered by the plan.
6. `Проверка результата` — verification commands and expected evidence after implementation.
7. `Оставшиеся решения пользователя` — human checkpoints that remain before execution, or `нет`.
8. `Source anchors` — plan steps, linked requirement IDs or section names, finding IDs, and hashes.

For `needs_work`, the Russian terminal summary must include:

1. `Что проверено` — plan path, linked spec/intent, and reviewed phases.
2. `Найденные ошибки и спорные места` — open CRITICAL findings and important WARNING findings.
3. `Что ещё нужно доработать` — concrete English-source edits required before rerun.
4. `Каких результатов не хватает` — missing or unsupported expected outputs, solved problems, requirements, or verification evidence.
5. `Где нужен пользователь` — exact unresolved fork or clarification, only when the checker cannot decide safely from sources.
6. `Source anchors` — finding IDs, plan steps, linked requirement IDs or section names, hashes, and short fragments.

During `plan`, describe expected outcomes only; actual implementation evidence belongs to `result`.

### Step 5 — Result-only optional HTML report

Intermediate stages (`intent`, `spec`, `plan`) do not invoke `html-report`; they update
frontmatter and the shared task page only. Cached quick-exit runs for `intent`, `spec`, and `plan` do not regenerate HTML. This removes per-step HTML work from the IDD→SDD chain.

HTML report generation is optional even at `result`. Ask the user in Russian whether to generate the HTML report after the result verdict is known. If the user declines, do not invoke `html-report`, do not create or refresh `docs/superpowers/reports/<topic>-results.html`, and finish with the terminal result summary only.

Only the `result` stage may offer to generate or refresh the chain HTML report. When the
user accepts, invoke the `html-report` skill (`skill: "html-report"`) with
`mode: chain`, output `docs/superpowers/reports/<topic>-results.html`, and pass a
complete single final report for the completed task. Determine `<topic>` from the
selected intent or plan basename minus `.md`, strip the `^YYYY-MM-DD-` date prefix, and
strip a trailing `-intent` or `-plan` suffix if present; fallback to the bare basename.

When generated, the final report is built from the selected source and every available
linked artifact, result reconciliation, review findings, verification evidence,
documentation evidence, and task-page lifecycle, evidence, subtasks, and changelog. For intent-backed execution, absent spec and
plan content is explicitly `n/a`; never invent it. The report is one self-contained
Russian HTML file: all visible report text must be Russian-only except technical terms,
paths, code identifiers, stage keys, hash keys, and short source fragments. It may use
tabs or sections for readability, but it is generated only after explicit user
acceptance at `result`, not incrementally by stage-owned tab merges.

**Final report payload (when accepted).** Reconstruct the full block set from current chain
artifacts and result evidence:

1. `<h2>` heading — «Итоговый отчёт — <topic> — <last_run>».
2. Executive summary — task goal, implementation outcome, and final verdict.
3. Artifact summary — selected-source commitments, available linked artifacts, explicit
   `n/a` stages, and result status.
4. Change inventory — every changed file or artifact grouped by implementation, tests,
   docs, wiki, skills, hooks, plugins, or generated assets; each row needs a brief,
   concrete Russian description of the specific change made within this task, why it
   changed, what result was obtained, and what evidence verifies it.
5. Reconciliation tables — selected-source commitment coverage, diff paths, available
   outcome/spec coverage, and excess or missing work.
6. Review and verification evidence — code review findings, fixed bugs, commands run,
   and pass/fail evidence.
7. Documentation evidence — repository docs, iwiki updates, unchanged-with-rationale
   docs, and `wiki_lint` result when iwiki is bound.
8. Decision propagation — any implementation-time decision drift and the artifacts that
   were updated or intentionally left unchanged.
9. Findings and summary — every finding plus the `OK` / `needs_work` verdict.

## Enriched final report payload

The final report blocks above are the minimum shape, not the desired depth. Reconstruct
a full enriched report on every `result` run, including cached quick-exit result runs.

All HTML report user-facing text is Russian only. This includes headings, diagram labels,
notes, table headers, filters, fallback messages, findings labels, summaries, navigation
labels, button labels, tooltips, titles, and placeholders. English is allowed only for technical terms, code identifiers, file paths, stage keys (`intent`, `spec`, `plan`, `result`), hash keys, source section names, and short source fragments that would lose meaning if translated.
Canonical diagram names below are internal identifiers; visible diagram titles in HTML
must be Russian unless the title is itself a technical term.
All markdown artifacts remain English: intent, spec, plan, implementation docs, wiki
pages, and test comments.

Visible Russian title map for canonical diagram identifiers:

- Outcome Chain -> Цепочка результатов
- Constraint Matrix -> Матрица ограничений
- Autonomy Map -> Карта автономии
- Context Map -> Карта контекста
- Requirement Coverage Map -> Карта покрытия требований
- Component Graph -> Граф компонентов
- Data Flow -> Поток данных
- Risk/Mitigation Map -> Карта рисков и мер
- Step DAG -> Граф шагов
- Artifact Impact Map -> Карта влияния на артефакты
- Verification Map -> Карта проверок
- Human Checkpoint Flow -> Поток человеческих контрольных точек
- Diff Reconciliation Graph -> Граф сверки diff
- Outcome Evidence Map -> Карта свидетельств результатов
- Excess/Gap Map -> Карта лишнего и пропусков
- Code Review Findings Map -> Карта замечаний code review
- Documentation Evidence Map -> Карта документационных свидетельств
- Decision Propagation Map -> Карта распространения решений
- Change Inventory Map -> Карта изменений
- Process Flow Map -> Карта процесса

The generated HTML report is a final closeout artifact at `result` when the user accepts report generation, not the approval surface for intermediate `intent`, `spec`, or `plan` stages.

Markdown artifacts remain the editable source of truth. If the user gives feedback on intent/spec/plan before implementation, fix the markdown source first and rerun the relevant `check-chain <stage>`; no HTML is offered or regenerated before `check-chain result`.

Do not invent requirements, dependencies, decisions, risks, or diagrams. Every narrative
sentence and every diagram edge must be anchored in the current artifact body, linked
chain artifacts, frontmatter, result diff evidence, or the conversation context available
to the stage. If the source lacks enough structure for a diagram, emit a compact matrix
plus a Russian note: `В источнике недостаточно структуры для полноценной схемы; показана
компактная матрица.`

The final report must include these common semantic blocks:

1. Executive overview — one to three Russian paragraphs explaining what the stage proves
   and why the completed task meets or does not meet the chain.
2. Source anchors — section labels or paths for the source material behind the narrative
   and diagrams.
3. Approval lens — what is safe, what is risky, what is blocked, and what needs human
   approval.
4. Mandatory semantic visualization — the diagrams below, or a fallback matrix with the
   explicit source-lacks-structure note. Add process diagrams when workflow, approval
   flow, hook order, command flow, or multi-step execution changed; add architecture or
   dependency diagrams when the diff changes boundaries between skills, hooks, plugins,
   scripts, docs, or runtime artifacts. If no diagram is warranted, record a Russian
   rationale explaining why a table is clearer than a diagram.
5. Expandable evidence — raw section details, long mappings, source fragments, and
   findings under `<details>`.
6. Phase/findings/verdict evidence — current validation state from frontmatter and
   `result_check`.

Mandatory rich visualizations in the final report. Include the `spec` and `plan` groups
only for plan-backed results; for intent-backed results, record those groups as `n/a`
without synthetic diagrams:

- `intent`:
  - `Outcome Chain`: problem/objective → desired outcomes → done-when criteria.
  - `Constraint Matrix`: steering constraints vs hard constraints, including language,
    offline, and security constraints.
  - `Autonomy Map`: full, guarded, proposal-first, and no-go decision zones.
  - `Context Map`: systems, modules, people, docs, and skills that interact with the
    change.
- `spec`:
  - `Requirement Coverage Map`: intent outcome → spec requirement → acceptance criterion.
  - `Component Graph`: modules, files, skills, docs, and boundaries affected by the
    design.
  - `Data Flow`: source artifacts → `check-chain` extraction → enriched payload →
    `html-report` rendering → user approval.
  - `Risk/Mitigation Map`: constraint or risk → mitigation or design response.
- `plan`:
  - `Step DAG`: dependency order between implementation steps.
  - `Artifact Impact Map`: plan step → files, skills, docs, report sections, or tests
    touched.
  - `Verification Map`: plan step → command/check → expected evidence.
  - `Human Checkpoint Flow`: proposal-first or no-go decisions derived from autonomy
    zones.
- `result`:
  - `Diff Reconciliation Graph`: selected-source commitments → changed paths →
    DONE/PARTIAL/MISSING/EXCESS.
  - `Outcome Evidence Map`: intent outcomes plus available spec requirements → diff or
    test evidence.
  - `Excess/Gap Map`: source-unmapped changes and missing commitments, grouped by severity.
  - `Change Inventory Map`: changed file or artifact → Russian change description → evidence.
  - `Code Review Findings Map`: changed code paths → reviewed risk → bug finding → fix evidence.
  - `Documentation Evidence Map`: behavior/architecture/user-facing change → doc or wiki update evidence.
  - `Decision Propagation Map`: implementation decision drift → intent/spec/plan/doc/wiki updates.
  - `Process Flow Map`: before/after process or approval flow when workflow changed.

Cached quick-exit runs for `result` must still ask whether to generate the optional HTML
report. If the user accepts, regenerate the same full enriched report from the current
source artifacts, stored frontmatter, and `result_check`, not a thinner status-only
report.

### Step 6 — Task-page persistence

After frontmatter is persisted, the parent agent uses `task-ledger` to read
`reference/tasks/<topic>`, update `Current State`, `TODO`, `Evidence`, and `Changelog`,
then append the idempotent stage event. Never let a subagent write MCP state or
acknowledge spool events.

Stage events are `gate / intent / OK|needs_work / <body-hash>`,
`gate / spec / OK|needs_work / <body-hash>`, and
`gate / plan / OK|needs_work / <body-hash>`. For `result`, persist the final verification
evidence first, then append `close` only when `result_check` is `OK`. Cached intent/spec/plan checks do not append a duplicate gate event.

For `workflow.continuation: execute`, mark `Spec: n/a` and `Plan: n/a` in the task page. execute records Spec and Plan as n/a in the task page.
For `full`, preserve all stage states. If MCP delivery fails, enqueue the redacted event
through `task-ledger`; completion-pending is used while spool events remain, even when
code verification passed. A task becomes `done` only after final evidence, empty spool,
successful wiki write, and `wiki_lint` pass without a new task-page finding. result writes final evidence before the close event. completion-pending is used while spool events remain.

## Rules (prohibited)

- Extending a phase checklist — the closed list keeps the check deterministic and the
  hash-cache reproducible.
- Inventing requirements absent from the source (and the conversation, for `intent`).
- Editing the artifact body (frontmatter is the only exception).
- Writing «вероятно подразумевается» without a textual anchor.
- (`result`) Closing with `OK` while confirmed bugs, missing selected-source commitments,
  failed checks, or required documentation updates remain unresolved.

## Stage profiles

| stage | dir | glob | hash key | state block | phases |
|---|---|---|---|---|---|
| intent | intents/ | *-intent.md | intent_hash | review | structure, completeness, clarity, consistency, alignment(advisory) |
| spec | specs/ | *-design.md | spec_hash | review | structure, coverage, clarity, consistency |
| plan | plans/ | *.md | plan_hash | review | structure, coverage, dependencies, verifiability, consistency |
| result | selected source | intent or plan | intent_hash or plan_hash | result_check | non-phased: git diff reconciliation |

### intent checklist

#### Phase 1: structure (CRITICAL)

Closed checklist (do NOT extend):
- Placeholders: `TODO`, `TBD`, `???`, `FIXME`
- All 7 template sections present: Objective, Desired Outcomes, Health Metrics, Strategic Context, Constraints, Autonomy Zones, Stop Rules
- Empty bullets / empty sections
- Broken internal section links (§X.Y, [link](#anchor))
- Duplicate section headings

#### Phase 2: completeness (CRITICAL)

Closed checklist (do NOT extend):
- Each constraint is bound to steering XOR hard (not both, not neither)
- Autonomy Zones cover all 4 zones (Full / Guarded / Proposal-first / No autonomy) or carry an explicit N/A for a zone
- Stop Rules contain ≥1 `Done when:` criterion
- Health Metrics are non-empty
- Strategic Context contains both `Interacts with:` and `Priority trade-off:`

#### Phase 3: clarity

Closed checklist (do NOT extend):
- Desired Outcomes are observable / user-facing, NOT implementation steps. An outcome phrased as "implemented / code written / function added" → **CRITICAL**. Observable but vague → WARNING.
- `Done when:` — a measurable result, not "code written". If it names an act of implementation instead of an observable result → **CRITICAL**.
- Health Metrics are measurable (a named metric, not a mood) → WARNING.
- Vague terms without a criterion: «быстро», «удобно», «надёжно», «достаточно», «при необходимости» → WARNING.

#### Phase 4: consistency (CRITICAL for contradictions)

Closed checklist (do NOT extend):
- Use the diff of changed sections from Step 2 (init-state) — do NOT recompute hashes; provide a summary of changes
- Intra-doc contradictions: constraint vs Desired Outcome; Health Metric vs Objective → CRITICAL
- **Status-guard:** if the body contains `**Status:** approved` but there is an open CRITICAL finding → create a `[CRITICAL]` finding «approved, но документ не валиден». Do NOT edit the `**Status:**` line — only the finding.

#### Phase 5: alignment (advisory — INFO/WARNING, NOT a gate, do NOT recompute on hash match)

Closed checklist (do NOT extend). Never emits CRITICAL; never blocks a phase transition or the final verdict:
- Conversation: do Objective and Desired Outcomes cover the original task the user described in the conversation? Is there an objective the user did not ask for? → INFO
- iwiki: does the intent contradict a documented decision, or do Health Metrics ignore components that reference this area? → WARNING. Requires the iwiki MCP tools `wiki_search` / `wiki_related` (bind the project domain first via `wiki_bind`).
- If the iwiki MCP server / `wiki_search` are unavailable — skip silently (like IDD Step 0). Do not block, do not mention the absence.

---
Next step after intent `OK`: honor its accepted continuation. `execute` goes directly to
implementation and finishes with intent-backed result reconciliation; `full` goes to
`superpowers:brainstorming`. If continuation is absent, recommend `execute|full` from
evidence and obtain user acceptance before proceeding.

### spec checklist

#### Phase 1: structure

Closed checklist (do NOT extend):
- Placeholders: `TODO`, `TBD`, `???`, `FIXME`
- Broken internal section links (§X.Y, [link](#anchor))
- Section numbering (gaps, duplicate numbers)
- Duplicate section headings

#### Phase 2: coverage

Closed checklist:
- Each task from the conversation context is covered by ≥1 spec requirement
- Each spec requirement is bound to a task (no "extras")
- Contradictions between requirements (§X says A, §Y says ¬A)

#### Phase 3: clarity

Closed checklist:
- Ambiguous wording without a criterion: «быстро», «удобно», «при необходимости», «достаточно», «надёжно»
- Requirements without an explicit DoD / acceptance criterion
- Inconsistent terms (one entity — different names)

#### Phase 4: consistency

Closed checklist:
- Use the diff of changed sections already computed in Step 2 (init-state) — do NOT recompute hashes
- Summary of changed sections and related findings

### plan checklist

#### Phase 1: structure

Closed checklist:
- Placeholders: `TODO`, `TBD`, `???`, `FIXME`
- Step/task numbering (gaps, duplicates)
- Duplicate step headings

#### Phase 2: coverage

Closed checklist:
- Each spec requirement is covered by ≥1 plan step
- Each plan step is bound to a spec requirement (no "extras")
- Each plan step names the user problem, intent outcome, or spec requirement it closes;
  missing closure mapping → WARNING, and closure that contradicts source scope → CRITICAL
- The plan summary can answer what will be implemented and which problems will be
  closed without inventing unstated work; unsupported closure claims → CRITICAL

#### Phase 3: dependencies

Closed checklist:
- Step order: using the result of step M in step N → M < N
- Cyclic dependencies between steps
- Artifact availability (a file/function mentioned in a step is created in a previous step)
- Hidden human decisions: a step depends on user choice, disputed scope, or a
  proposal-first/no-go autonomy zone but does not mark a HUMAN CHECKPOINT
- Contradictory artifacts: plan instructions conflict with linked intent/spec/docs/wiki
  and the conflict is not resolved before execution

#### Phase 4: verifiability

Closed checklist:
- Each step has a measurable definition of done (DoD)
- Steps with no explicit result ("work through", "study", "improve" without an output)
- Steps with no verification command / expected output
- Each step has a measurable expected output that can appear in result reconciliation
- Verification evidence is specific enough to prove the expected output after execution
- The plan distinguishes expected outcomes from actual result evidence

#### Phase 5: consistency

Closed checklist:
- Use the diff of changed plan/spec sections already computed in Step 2 (init-state) — do NOT recompute hashes
- Summary of changed sections
- Plan text that claims implementation is already completed before `result` evidence
  exists → CRITICAL
- Repeated user review requests asking for errors, completeness, and final outcomes are
  answered by the plan summary sections, not by a generic approval prompt only

### result reconciliation and review

Result includes a focused code review in addition to diff reconciliation. It verifies
that the selected source was executed, the implementation is not obviously buggy,
required checks were run, confirmed bugs were fixed, and documentation stayed current.

**Result has two source modes:**

- **Intent-backed:** an explicit intent path whose frontmatter has
  `workflow.route: chain` and `workflow.continuation: execute`. Spec and plan must be
  absent for this topic. Reconcile directly against intent outcomes and constraints.
- **Plan-backed:** a plan path for `workflow.continuation: full`, or a legacy plan with
  no workflow marker. Preserve existing intent/spec/plan reconciliation.

Never infer intent-backed mode merely because a plan is missing. It requires the
explicit workflow marker or `$check-chain result <intent-path>` plus user confirmation
to set that marker. Reject a plan source for `execute` and an intent source for `full`.

#### Step 1. Select the result source

- Read the explicit file from `$ARGUMENTS` when present.
- A path under `docs/superpowers/intents/` selects intent-backed mode only when its
  workflow marker is `chain/execute`.
- A path under `docs/superpowers/plans/` selects plan-backed mode. Extract `chain.intent`
  and `chain.spec`; if absent, resolve them from the plan topic.
- With no explicit path, resolve the topic. Select its intent when marked
  `chain/execute`; otherwise require its plan.
- If neither valid source exists, report both accepted forms and stop:
  `$check-chain result path/to/*-intent.md` or `$check-chain result path/to/*-plan.md`.
- In plan-backed mode, warn when intent or spec is absent and continue with available
  documents. In intent-backed mode, missing spec and plan are expected.

#### Step 2. Load the documents

- **Both modes:** read intent Objective, Desired Outcomes, Health Metrics, Constraints,
  and Stop Rules.
- **Plan-backed:** also read spec requirements/Success Criteria and every plan step.
- **Intent-backed:** confirm `workflow.route: chain` and
  `workflow.continuation: execute`; do not invent spec requirements or plan steps.

#### Step 3. Get the git diff

```bash
git diff HEAD
```

If `--since=<ref>` is passed: `git diff <ref>`.

If the diff is empty — report: «Нет незакоммиченных изменений. Запусти после внесения изменений или передай `--since=<ref>`.»

#### Step 4. Reconcile source commitments against the diff

**Plan-backed:** for each plan step, match explicit paths and semantic evidence as
`DONE`, `PARTIAL`, or `MISSING`; identify `EXCESS` paths with no corresponding step.

**Intent-backed:** create a change inventory and map every changed path to at least one
Desired Outcome, Hard Constraint implementation need, or verification requirement.
Unmapped paths are `EXCESS`. Do not create synthetic steps.

#### Step 5. Check intent + spec coverage

- In both modes, require evidence for every Desired Outcome and `Done when` criterion;
  verify Health Metrics and Hard Constraints were not degraded or violated.
- In plan-backed mode, also require evidence for every spec requirement / Success
  Criterion and plan step.
- In intent-backed mode, a missing Desired Outcome or `Done when` result is `CRITICAL`;
  incomplete Health Metric evidence or an `EXCESS` path is `WARNING` unless it proves a
  scope or hard-constraint violation, which is `CRITICAL`.
- Every finding references the exact source commitment and current evidence.

#### Step 6. Focused code review

Review every changed implementation, test, script, config, and documentation path in
the diff. This is not a broad repository review; limit findings to regressions and
risks introduced by the current result diff.

Closed checklist (do NOT extend):

- Correctness: logic errors, missing branches, wrong defaults, stale state, broken
  path handling, malformed data handling, or command injection risks introduced by
  the diff.
- Integration: changed APIs, hooks, skills, CLI flags, config keys, or file contracts
  still match their callers and documented contracts.
- Tests: new or changed behavior has focused tests, and verification required by the
  selected intent or plan was run or has a documented blocker.
- Error handling: realistic failure modes introduced by the diff are handled or
  intentionally surfaced.
- Docs: behavior, architecture, user-facing workflow, or chain-contract changes are
  reflected in project docs and iwiki when the project has a bound iwiki domain.

Findings use the same severity table below. Each bug finding must name the changed path,
the concrete failure mode, the fix required, and the evidence needed to prove the fix.

#### Step 7. Fix bugs, verify, and update docs

Fix every confirmed bug before writing `result_check.verdict: OK`. Apply the smallest
source change that resolves the finding, rerun the relevant test or command, and record
the evidence in the final report. If a finding cannot be fixed in this pass, keep it open
and set `result_check.verdict: needs_work`.

Documentation evidence is required for behavior, architecture, or user-facing changes.
When iwiki is bound for the project, update the relevant wiki page through iwiki MCP
tools and rerun `wiki_lint`; otherwise update the repository docs that describe the
changed behavior. Missing required documentation is at least `WARNING`; stale or
contradictory documentation for the changed behavior is `CRITICAL`.

If implementation changed an approved decision, contract, scope boundary, command
semantics, report language rule, or verification strategy, propagate that decision
through the chain before result can pass:

1. Update the earliest affected markdown artifact (`intent`, `spec`, or `plan`) so it
   describes the implementation that actually shipped, including the reason for the
   decision change.
2. Rerun the affected upstream `check-chain <stage>` validations so their frontmatter
   hashes, findings, and task-page gate events match the revised source.
3. Update repository docs and iwiki pages that present the old decision.
4. Rerun `check-chain result <source>` after those updates, using the same intent or plan
   source mode and the new diff evidence.

Do not write `result_check.verdict: OK` while intent, spec, plan, repository docs, or iwiki describe stale decisions. A stale cross-chain artifact is `CRITICAL`; an intentionally unchanged artifact requires a recorded rationale in the final report.

#### Step 8. Write state into the selected source

Before offering the optional report, write `result_check` into the selected source
artifact frontmatter without changing its body. This makes the current verdict and hash
available to the first generated report.

1. Compute the selected source body hash via the canonical algorithm.
2. Determine the verdict. `OK` requires no open CRITICAL finding, missing selected-source
   commitment, confirmed unfixed bug, failed required verification, or stale required
   documentation; otherwise use `needs_work`.
3. For intent-backed mode, write:
   ```yaml
   result_check:
     verdict: OK | needs_work
     source: intent
     intent_hash: <intent body hash>
     last_run: <today>
     reviewed: true
     docs_checked: true
   ```
4. For plan-backed mode, write the existing compatible shape plus explicit source:
   ```yaml
   result_check:
     verdict: OK | needs_work
     source: plan
     plan_hash: <plan body hash>
     last_run: <today>
     reviewed: true
     docs_checked: true
   ```

After an OK result, use the `git-workflow` chain completion step.
It invokes `chain-gate.py --finish` for the canonical topic before completion.

#### Step 9. Optional report offer

After result reconciliation, terminal verdict, and the Step 8 state write, ask the user
whether to generate the optional final HTML report. If the user declines, skip
`html-report` and finish with terminal evidence only.

If the user accepts, emit the single final report through the shared **Step 5 —
Result-only optional HTML report** flow (`html-report`, `mode: chain`) with the full
final payload, including the persisted current `result_check`. The reconciliation
content must include:

- Reconciliation table — plan-backed uses one row per plan step with `DONE` / `PARTIAL`
  / `MISSING` / `EXCESS`; intent-backed uses one row per intent outcome, Stop Rule, and
  `EXCESS` path, with matched diff and verification evidence.
- Coverage — each Desired Outcome and each requirement / Success Criterion (from
  reconciliation Step 5) → reflected in the diff, or a finding.
- Code review findings — every changed path reviewed in Step 6, with bug/risk status,
  severity, fix evidence, and verification evidence.
- Documentation evidence — repository docs and iwiki pages updated or intentionally
  unchanged, with `wiki_lint` result when iwiki is bound.
- Decision propagation — every implementation-time decision change mapped to the
  updated intent/spec/plan/docs/wiki artifact or an explicit unchanged rationale.
- Findings — every `[CRITICAL]` / `[WARNING]` / `[INFO]` from the severity table.
- Summary — the `verdict` badge (`OK` / `needs_work`).

Do not depend on existing intent / spec / plan report tabs. When the report is
requested, build it from the current markdown artifacts and result evidence.

#### Severity

| Severity | Condition |
|----------|-----------|
| `[CRITICAL]` | A selected-source commitment is absent; a confirmed bug remains unfixed; required verification fails; docs contradict changed behavior; an intent/spec/plan/wiki decision is stale |
| `[WARNING]` | A commitment is partial; excess changes lack a source link; required documentation or verification evidence is incomplete |
| `[INFO]` | A semantic discrepancy; an intent outcome is partially reflected; documentation is intentionally unchanged with rationale |

## Run modes

### Whole chain (sequential gate) — no stage argument

1. Resolve `<topic>` from the argument or the most-recently-modified artifact; locate
   every existing stage file for that topic.
2. Confirm the set once: «Проверю chain `<topic>`: intent=…, spec=…, plan=…. Верно?»
3. Read `workflow.route` and `workflow.continuation` from intent frontmatter. A chain
   intent with no accepted continuation stops after intent and asks for `execute|full`.
   When workflow markers are absent but a plan exists, a legacy plan selects the
   plan-backed compatibility path; validate every available upstream artifact, then the
   plan and result. Do not require new workflow markers for that legacy chain.
4. For each selected stage:
   - `execute` runs `[intent, result(intent)]`, records spec/plan as `n/a`;
   - `full` runs `[intent, spec, plan, result(plan)]` and treats a missing selected
     artifact as a blocker;
   - legacy plan-backed runs every available upstream stage, then `[plan, result(plan)]`;
   - an unrelated artifact absent from the selected route is `n/a`;
   - Step 0 quick-exit passes → `✓ cached`, continue;
   - else run the stage's full Step 1–6 (findings → verdicts → frontmatter → task-page event; only `result` may offer the optional final HTML report);
   - stage ends `needs_work` (open CRITICAL) → STOP: «chain остановлен на `<stage>`,
     почини и перезапусти». Do not run downstream stages.
5. `result` needs a `git diff`. Reached with an empty diff → emit INFO
   «result pending implementation», chain verdict `OK up to intent` for `execute` or
   `OK up to plan` for plan-backed, and keep the task lifecycle `in-progress` (not `done`).
   Non-empty diff → reconcile; on `OK` persist final evidence before the close event.
6. Print the chain summary and, when `result` ran and the user accepted the report, the path to the final HTML report.

### Single stage — `$check-chain <stage> [path]`

Run Step 0–6 for exactly that one stage. `intent`, `spec`, and `plan` write validation
frontmatter plus the task-page gate event and do not generate HTML. `result` additionally offers
the optional single final report for the completed task.

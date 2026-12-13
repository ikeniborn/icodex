---
result_check:
  verdict: OK
  source: plan
  plan_hash: a47b337a3f69c7a4
  last_run: 2026-12-13
  reviewed: true
  docs_checked: true
review:
  plan_hash: a47b337a3f69c7a4
  last_run: 2026-12-13
  phases:
    structure: { status: passed }
    coverage: { status: passed }
    dependencies: { status: passed }
    verifiability: { status: passed }
    consistency: { status: passed }
  findings:
    - id: F-001
      phase: dependencies
      severity: WARNING
      section: "Task 3. Route work before loading procedures (R1, R2)"
      section_hash: 9c0db9ea73db08af
      fragment: "Preserve the .claude-isolated/CLAUDE.md symlink."
      text: "Editing both template paths could replace the symlink."
      fix: "Edit the canonical file and verify the link target."
      verdict: fixed
      verdict_at: 2026-12-13
    - id: F-002
      phase: verifiability
      severity: WARNING
      section: "Task 7. Verify delivery across both launchers (R1–R4)"
      section_hash: 67f9dc45f80ca4d6
      fragment: "Do not count importing a file as a test pass."
      text: "Direct Python invocation may execute zero tests."
      fix: "Require a native runner with a nonzero count for non-standalone modules."
      verdict: fixed
      verdict_at: 2026-12-13
chain:
  intent: docs/superpowers/intents/2026-12-13-harness-plugin-task-modes-intent.md
  spec: docs/superpowers/specs/2026-12-13-harness-plugin-task-modes-design.md
---
# Harness task modes and plugin activation implementation plan

> **For agentic workers:** Use superpowers:executing-plans for inline execution after approval. Use superpowers:subagent-driven-development only with separate delegation authorization. Track steps with checkboxes.

**Goal:** Keep task selection in the harness and remove unsolicited plugin instructions while preserving loop and completion checks.

**Architecture:** Each launcher owns its local resources. Native hooks enforce the same rules through host-specific events. Install replacement checks before disabling the corresponding global registration.

**Tech Stack:** Bash, Python 3 standard library, existing JSON and TOML settings, Markdown skills.

**Spec:** [Approved design](../specs/2026-12-13-harness-plugin-task-modes-design.md) (`18909af7e6ffe5ed`). Read the [intent](../intents/2026-12-13-harness-plugin-task-modes-intent.md) (`6a0d98c75a5770e9`) first.

## Global Constraints

- Use the verified sibling worktrees on `dev-harness-plugin-task-modes`. Keep one task page. Run each shared task in both worktrees.
- Paths below use H for .codex-isolated in icodex and .claude-isolated in iclaude. L denotes plugins/loen in icodex and plugin/loen in iclaude.
- Preserve the existing topic, task-ledger, worktree, permission and verification rules.
- Do not depend on reloading the host plugin catalog or changing the parent process environment from a child process.
- Preserve explicit advisory, enforce and strict behavior. A successful check grants no publication permission.
- HUMAN CHECKPOINT. Stop affected work for ambiguous active state, conflicting explicit off, missing enforcement events or proposed changes to overrides or formats. Report the exact conflict. Never bypass approvals or discard history.
- Use isolated temporary homes and workspaces. Never modify the running session's home. Keep patches out of generated caches. Restore only proven managed links and settings on rollback.
- Each step inherits its task's R identifiers and check command. Expected results describe future evidence. Record command, exit, repository revision and relevant file hashes on the task page.
- For each code task, run the focused check after adding the failing case. Confirm the named failure. After the change, require exit 0. Check changed shell files with bash -n and Python files with python3 -m py_compile.
- For each commit below, stage only the named changed files. Inspect git diff --cached --stat and git diff --cached --check. Require no unrelated paths or whitespace errors. Verify the commit with git show --stat -1. Never push during this plan.

## Work sequence

### Task 1. Capture the startup baseline (R1, R2, R3)

**Files:** Create tests/test_task_modes.sh in each repository. Use the temporary home setup from icodex tests/test_plugin.sh and iclaude tests/test_settings_managed_region.sh.

**Interface:** Run the script with one case name. Each case must return 0 on success and nonzero on assertion failure. Save baseline counts outside the checkout for the final comparison.

- [ ] 1.1 Capture the managed global instruction bytes, enabled plugin keys, skill names and hook commands from a fresh and a second launch. Use the real launcher with its final client replaced by a recording fixture. Exclude credentials and unrelated configuration. Expect identical managed entries across repeated launches.
- [ ] 1.2 Add the baseline case. Verify that a missing global instruction file fails. Use the maintained templates below and count injected plugin instructions separately. Record the input revisions before edits.

```bash
if test -f .codex-isolated/AGENTS.md; then
  rules=.codex-isolated/AGENTS.md
else
  rules=.claude-isolated/CLAUDE.md
fi
test -s "$rules" || exit 1
LC_ALL=C wc -c < "$rules"
bash tests/test_task_modes.sh baseline
```

- [ ] 1.3 Commit the passing fixture as `test(harness): capture isolated startup state`.

### Task 2. Protect chain completion before removing the finishing skill (R4)

**Files:** Modify H/hooks/chain-gate.py, H/skills/git-workflow/SKILL.md, H/skills/check-chain/SKILL.md and tests/test_task_modes.sh. Extend icodex tests/test_idd_gate.sh and iclaude .claude-isolated/tests/test_chain_gate.py.

**Interface:** Add a completion-only invocation of chain-gate.py with arguments `--finish TOPIC`. Return 0 for matching evidence and 2 for a refusal. Keep the existing hook stdin interface.

- [ ] 2.1 In the finish case, create isolated intent and plan fixtures with the native body_hash function. Start with a valid plan for a different topic. Confirm it cannot finish this topic. Check both continuations with absent, failed, stale, wrong-source and valid results.

```bash
rc=0
python3 "$gate" --finish sample-topic || rc=$?
test "$rc" -eq 2 || exit 1
```

- [ ] 2.2 Resolve the approved intent for the exact topic. Read its accepted continuation. For full, follow the plan's chain links back to that intent. Refuse ambiguous candidates. Use validated(path, rule) on the selected file. Add the intent result rule to icodex. Retain the existing legacy plan default for an omitted source.

```python
result_check = read_frontmatter(path).get("result_check")
if not isinstance(result_check, dict):
    return 2
source = {"execute": "intent", "full": "plan"}[continuation]
rule = STAGE_RULES["result_intent" if source == "intent" else "result"]
if result_check.get("source", "plan") != source or not validated(path, rule):
    return 2
return 0
```

- [ ] 2.3 Require the command at chain completion in git-workflow. Stop on failure and name check-chain result. Keep ordinary startup, intermediate commits, direct and loop work outside this invocation. Replace check-chain instructions that depend on the finishing skill. Verify those four paths do not call the validator.

```bash
bash tests/test_task_modes.sh finish
if test -f tests/test_idd_gate.sh; then
  bash tests/test_idd_gate.sh
else
  python3 .claude-isolated/tests/test_chain_gate.py
fi
```

- [ ] 2.4 Commit as `fix(workflow): validate the selected result at chain completion`.

### Task 3. Route work before loading procedures (R1, R2)

**Files:** Modify .codex-isolated/AGENTS.md and .claude-isolated/AGENTS.md. Preserve the .claude-isolated/CLAUDE.md symlink. Modify H/skills/fix-intent/SKILL.md and tests/test_task_modes.sh. Create H/skills/fix-intent/references/task-modes.md for the chain procedure. Update icodex tests/test_workflow_boundaries.sh.

**Interface:** Use the existing workflow.route and workflow.continuation fields. A loop uses the native workspace. Direct creates no chain document.

- [ ] 3.1 Add the routing case. Assert that an approved execute intent cannot trigger brainstorming. Check both new and resumed tasks. Reject unconditional Superpowers startup, duplicate Git procedures and instructions that select a loop by complexity.
- [ ] 3.2 Keep the selector and common rules in the global templates. Move detailed chain instructions to the reference. Replace the unconditional iclaude fix-intent handoff. Preserve validation before approval. Apply this decision table to both launchers.

```text
bounded request -> direct -> scoped checks -> ledger
accepted chain -> checked intent -> user approval -> accepted continuation
execute -> implementation -> result(intent)
full -> checked and approved design -> checked and approved plan -> implementation -> result(plan)
explicit LoEn request -> native procedure
active loop alone -> enable protections without advancing a stage
```

- [ ] 3.3 Verify that each ordinary bounded prompt produces zero planning or loop prompts. Reject skipping any required approval. Verify one task record on resume. Check instruction size against Task 1. In iclaude verify that readlink .claude-isolated/CLAUDE.md still returns AGENTS.md.

```bash
bash tests/test_task_modes.sh routing
if test -f tests/test_workflow_boundaries.sh; then
  bash tests/test_workflow_boundaries.sh
fi
```

- [ ] 3.4 Commit as `refactor(workflow): load procedures after selecting the task mode`.

### Task 4. Replace global Superpowers activation (R2)

**Files:** Modify icodex lib/plugin/superpowers.sh, .codex-isolated/config.toml and tests/test_plugin.sh. Modify iclaude .claude-isolated/settings.json and tests/test_settings_managed_region.sh. Create iclaude scripts/vendor-selected-superpowers.sh and .claude-isolated/skills/_shared/superpowers/ for selected upstream payloads, license and version. Add H/skills/<skill>/SKILL.md entry points for the ten names below. Extend both tests/test_task_modes.sh and H/hooks/chain-gate.py.

**Interface:** Entry points carry the native skill name and a short eligibility description. Keep payloads outside automatic skill discovery. Resolve icodex from vendor/superpowers/pin and iclaude from its shipped resources. Preserve the Skill event in iclaude and skill-read detection in icodex.

- [ ] 4.1 Add the skills case. Fail on global enablement, a duplicate entry, unselected startup instructions or missing selected references. Resolve the packaging source from the approved icodex worktree using its pin. Keep runtime lookup local to each installation. Seed an old managed link, an unrelated symlink and a user file. Check unchanged user content and link targets.
- [ ] 4.2 Use the same reviewed selection in both repositories. Import the ten upstream skill directories with their relative resources from the pinned 6.3.0 source at packaging time for iclaude. Rename payload SKILL.md files to procedure.md outside the discoverable catalog. Keep the license and provenance. Require a clean offline launch without an installed marketplace cache in iclaude.

```bash
scoped=(systematic-debugging test-driven-development verification-before-completion requesting-code-review receiving-code-review)
planned=(brainstorming writing-plans executing-plans)
delegated=(subagent-driven-development dispatching-parallel-agents)
for name in "${scoped[@]}" "${planned[@]}" "${delegated[@]}"; do
  test -s "$source/skills/$name/SKILL.md" || exit 1
done
```

- [ ] 4.3 Disable superpowers@superpowers-dev and superpowers@claude-plugins-official in their respective managed plugin tables. Retain the marketplace. In icodex replace the all-skills link loop with managed entry points. Remove only links with a matching managed source generation and skill name before installing the new links. Refuse collisions without replacing user data. Preserve unrelated managed settings.
- [ ] 4.4 Gate planned procedures on full and the corresponding reviewed artifact. Gate delegated procedures on full and authorization. Keep using-superpowers, using-git-worktrees and finishing-a-development-branch out of managed discovery. Verify no upstream reference restores them. Test missing payloads, clean and upgraded homes, repeat launches and rejected direct planning. Expect no automatic global fallback.

```bash
bash tests/test_task_modes.sh skills
if test -f tests/test_plugin.sh; then
  bash tests/test_plugin.sh
else
  bash tests/test_settings_managed_region.sh
fi
```

- [ ] 4.5 Commit as `feat(skills): expose selected procedures without global Superpowers startup`.

### Task 5. Resolve LoEn state and bootstrap locally (R3)

**Files:** Create H/hooks/loen-dispatch.py, H/skills/loop-start/SKILL.md and tests/test_task_modes_loen.py in each repository. Consume L/hooks/loen_common.py, L/hooks/loen_artifacts.py, L/assets/templates and L/skills/loop-start/SKILL.md. Keep the icodex runtime tied to the matching vendored resources.

**Interface:** Expose resolve_state(root) returning a pair of state and optional topic. Use inactive, active and ambiguous. Accept bootstrap through the dispatcher with --start TOPIC and native setup inputs. Supply the actual plugin root to the native procedure.

- [ ] 5.1 Add a standalone Python test entry point that executes each assertion and exits nonzero on failure. In temporary directories test a missing root, completed history, a valid current topic, an unreadable policy and multiple active candidates without a valid pointer. Load the dispatcher using runpy.run_path under a non-main name. Require no writes from resolution.

```python
with tempfile.TemporaryDirectory() as directory:
    root = pathlib.Path(directory)
    assert resolve_state(root) == ("inactive", None)
    assert list(root.iterdir()) == []
```

- [ ] 5.2 Resolve the worktree and native artifact root. Validate the icodex current/loop.yaml with parse_loop_yaml_checked. In iclaude read the current slug and check its parsed policy. Without a usable selector, distinguish zero, one and several valid active topics where native lookup permits scanning. Do not select by sort order. Treat invalid active state as ambiguous.
- [ ] 5.3 Expose the explicit entry without global loop instructions. Validate the topic before any write. Resolve the native procedure and pass its approved inputs to scaffold_topic. Preserve existing workspace data on resume. Limit bootstrap to setup artifacts. Return the native next checkpoint without launching a stage.

```python
# icodex receives the named setup values collected by its loop-start procedure.
base = loen_artifacts.scaffold_topic(artifact_root=root, template_dir=templates,
    topic=topic, objective=objective, mutable_scope=mutable_scope,
    protected_scope=protected_scope, verifier_command=verifier_command,
    quality_gate_command=quality_gate_command, created_date=created_date)
# iclaude uses its own positional interface in the other repository.
loen_artifacts.scaffold_topic(topic, str(templates), str(root))
```

- [ ] 5.4 Require exit 0 for all state cases. Confirm invalid slugs or an unavailable resource cause zero writes. Compare existing attempts and policy bytes before and after a resume probe.

```bash
python3 tests/test_task_modes_loen.py
```

- [ ] 5.5 Commit as `feat(loen): resolve native loop state and defer bootstrap instructions`.

### Task 6. Switch to event-driven loop protection (R3)

**Files:** Extend H/hooks/loen-dispatch.py, tests/test_task_modes_loen.py and tests/test_task_modes.sh. In icodex change lib/plugin/loen.sh and .codex-isolated/hooks.json. In iclaude change .claude-isolated/settings.json and lib/launcher/launch.sh. Use L/hooks/hooks.json as the matcher source. Update tests/test_loen_plugin.sh in both repositories and tests/test_loen_hooks_wiring.sh in iclaude.

**Interface:** Read one native JSON hook event on stdin. Forward it to the matching native guard processes. Preserve native diagnostics, audit output and block status 2. Use the same state resolver during launch and per event. In iclaude invoke the startup probe from lib/launcher/launch.sh before client handoff. In icodex invoke it from ensure_loen_wiring.

- [ ] 6.1 Replay PreToolUse, PostToolUse and Stop in isolated worktrees. Require zero native calls when inactive. Require one invocation per matching handler when active. Start a loop without restarting the client. Attempt a protected edit and then restart. Repeat with explicit off, advisory, enforce and strict. Set ICODEX_LOEN_MODE in icodex and LOEN_MODE in iclaude.

```python
event = {"hook_event_name": "PreToolUse", "tool_name": "Write",
         "tool_input": {"file_path": str(worktree / "protected.txt"), "content": "x"}}
probe = subprocess.run([sys.executable, str(dispatcher)], cwd=worktree,
                       input=json.dumps(event), text=True, env=enforcing_env)
assert probe.returncode == 2
assert not (worktree / "protected.txt").exists()
```

- [ ] 6.2 Register the dispatcher once per native event matcher. Disable the global LoEn entry in the same change. Remove the unconditional icodex export of off for an unset control. Pass the selected level only to hook children. Keep an unset default of advisory in icodex and enforce in iclaude. Surface conflicting explicit off without modifying it. Check the effective merged settings after a second launch.
- [ ] 6.3 Bind the active topic to the worktree and host session before a closing edit. Retain the pending topic for Stop even after its status changes. Use host session state outside tracked files. Retain the pending record across restarts. Reconcile only an exact worktree and topic match before resuming protection. Consume pending evidence before the inactive return. Reject a mismatched topic or missing required event. Do not clear the pending topic on refusal. Verify unrelated completed history stays inert.

```text
explicit bootstrap -> native setup and checkpoints
pending closure + Stop -> native evidence-gate -> release only after success
invalid selection -> refuse affected mutations and report the worktree
active -> native guards and audit in manifest order
inactive -> exit 0 without native handlers
```

- [ ] 6.4 Check native Stop with incomplete evidence, then provide the required files and retry. Expect one successful closure and ordinary routing on the next event. Confirm advisory warns and enforcement blocks. Compare history, task identity and audit counts after restart.

```bash
python3 tests/test_task_modes_loen.py
bash tests/test_task_modes.sh loop
bash tests/test_loen_plugin.sh
if test -f tests/test_loen_hooks_wiring.sh; then
  bash tests/test_loen_hooks_wiring.sh
  python3 tests/test_loen_evidence_gate.py
else
  bash tests/test_loen_enforcement_hooks.sh
fi
```

- [ ] 6.5 Commit as `feat(loen): dispatch native checks without global plugin activation`.

### Task 7. Verify delivery across both launchers (R1–R4)

**Files:** Extend both tests/test_task_modes.sh files. Update both README.md files, the native L/README.md files and the affected runtime wiki sections in their authorized projects. Regenerate the icodex LoEn payload with scripts/vendor-loen.sh for changed LoEn sources. Inspect the generated diff against the source changes. Do not edit the cache by hand.

**Interface:** The integration case compares the Task 1 baseline with effective startup state. Store evidence on the shared task page. Keep measured output separate from this plan.

- [ ] 7.1 Run the isolated integration case with the real launcher path. Compare counts and list any remaining instruction sources. Check both new and previously populated homes. Fail if global plugin instructions remain or a selected procedure cannot resolve.

```bash
bash tests/test_task_modes.sh integration
git diff --check
```

- [ ] 7.2 Exercise the real clients in isolated workspaces. Record direct, execute, full, explicit start, active restart, failed closure and successful closure observations. Require zero unsolicited prompts, lost artifacts, duplicate tasks, skipped approvals or missed enforced violations. Record any unavailable host as a verification gap. A recording fixture alone cannot establish client behavior.
- [ ] 7.3 Document first start, automatic checks, explicit settings, completion and recovery. Verify links and compare the documented modes with the observed matrix. Commit scoped documentation and integration tests as `docs(workflow): document verified task modes and activation`.
- [ ] 7.4 Run each repository's full suite once on its stable fingerprint in an isolated test environment. Check test entry points and prerequisites before running them. Do not contact live services without authorization. Record omissions and failures separately. Require all applicable checks to pass before claiming full verification. For Python modules without a standalone runner, invoke their native test runner and verify a nonzero test count. Do not count importing a file as a test pass.

```bash
set -e
if test -f icodex.sh; then
  for t in tests/test_*.sh; do bash "$t"; done
else
  for t in tests/test_*.sh tests/test-*.sh; do bash "$t"; done
  for t in tests/test_*.py tests/test-*.py; do python3 "$t"; done
  for t in tests/test_*.cjs; do node "$t"; done
  python3 .claude-isolated/tests/test_chain_gate.py
fi
```

- [ ] 7.5 Check native specifications and graph availability per repository. Use repository search if unavailable. Update authorized wiki documentation with verified behavior. Record changed paths, revisions, checks, fingerprints and measured outcomes. Run wiki_lint and resolve new findings. Run check-chain result against this plan across both diffs. Require OK before the Task 2 completion command. Preserve separate publication approval.

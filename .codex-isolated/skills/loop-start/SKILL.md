---
name: loop-start
description: Use only for an explicit LoEn start or a named LoEn procedure.
---

# Load the requested LoEn procedure

1. Resolve the project worktree and its task page.
2. Run this command from the worktree.

```bash
PLUGIN="$(python3 "$CODEX_HOME/hooks/loen-dispatch.py" --plugin-root)"
```

3. Read the requested `$PLUGIN/skills/<name>/SKILL.md`. Resolve subsequent native skill references from that directory.
4. For a native role, read `$PLUGIN/agents/loen-<role>.toml`. Preserve role permissions and delegation requirements. Stop if a required role is unavailable.
5. For a new topic, follow the native `loop-start` procedure. Collect the required setup values before scaffolding.
6. Replace only the scaffold step with this command. Use the approved topic and scope.

```bash
python3 "$CODEX_HOME/hooks/loen-dispatch.py" --start "$TOPIC" --objective "$OBJECTIVE" --mutable-scope "$MUTABLE" --protected-scope "$PROTECTED" --verifier-command "$VERIFIER" --quality-gate-command "$GATE" --created-date "$DATE"
```

Repeat the scope options for additional globs. Omit the protected scope option for an empty list. Stop on error. Preserve existing workspace data on resume.
Follow the native checkpoints and approvals. Do not advance a stage on activation.
Mirror material milestones to the same task page.

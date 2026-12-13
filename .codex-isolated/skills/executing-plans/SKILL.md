---
name: executing-plans
description: Execute inline only for accepted chain/full after a checked and approved plan.
---

Execute inline only for accepted chain/full after a checked and approved plan.
If the prerequisite fails, stop before loading the procedure.
Keep the selected route, approval gates, and git-workflow rules.
Require explicit user authorization in this session before delegation.
If a resource is unavailable, report its path and stop.
Do not enable the global plugin.

Run this command to read the procedure.

```bash
python3 "$CODEX_HOME/skills/_shared/superpowers.py" executing-plans
```

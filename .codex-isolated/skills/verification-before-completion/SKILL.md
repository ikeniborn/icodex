---
name: verification-before-completion
description: Check completion evidence on demand.
---

Use on demand for direct, chain/execute, or chain/full.
If the prerequisite fails, stop before loading the procedure.
Keep the selected route, approval gates, and git-workflow rules.
Require explicit user authorization in this session before delegation.
If a resource is unavailable, report its path and stop.
Do not enable the global plugin.

Run this command to read the procedure.

```bash
python3 "$CODEX_HOME/skills/_shared/superpowers.py" verification-before-completion
```

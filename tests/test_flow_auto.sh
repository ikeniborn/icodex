#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
bash -n "$ROOT/icodex.sh" "$ROOT/lib/command/args.sh" "$ROOT/lib/flow_auto/flow_auto.sh"
python3 -B -m py_compile "$ROOT/lib/flow_auto/autopilot.py" "$ROOT/.codex-isolated/hooks/flow-gate.py" "$ROOT/tests/test_flow_auto.py"
python3 -B "$ROOT/tests/test_flow_auto.py" -v

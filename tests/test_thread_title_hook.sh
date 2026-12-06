#!/usr/bin/env bash
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$ROOT/tests/helpers.sh"

# Existing sessions can still execute the previously registered command.
output="$(python3 -S "$ROOT/.codex-isolated/hooks/thread-title.py" </dev/null 2>&1)"
assert_eq "cached thread-title hook exits successfully" "0" "$?"
assert_eq "cached thread-title hook is silent" "" "$output"
finish

#!/usr/bin/env bash
# Unprivileged checks. The live host trial is an explicit administrator operation.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$ROOT/tests/helpers.sh"
script="$ROOT/scripts/icodex-apparmor.sh"

assert_exit "policy requires an explicit directory" 1 bash "$script" render
assert_exit "reject filesystem root" 1 bash "$script" render /
assert_exit "reject traversal" 1 bash "$script" render "$ROOT/../"
assert_exit "reject relative paths" 1 bash "$script" render .
assert_exit "reject unknown actions" 1 bash "$script" reset
if [[ "$ROOT" == /home/*/* && -O "$ROOT" && -w "$ROOT" && "$ROOT" =~ ^[a-zA-Z0-9._/-]+$ ]]; then
  fixture="$(mktemp -d "$ROOT/.aa-test.XXXXXXXX")" || exit 1
  trap 'rmdir "$fixture/*" "$fixture"' EXIT
  mkdir "$fixture/*"
  assert_exit "reject AppArmor globs" 1 bash "$script" render "$fixture/*"
  profile="$(bash "$script" render "$fixture")"
  assert_contains "fixed executable attachment" "$profile" 'profile icodex-bwrap /opt/icodex-bwrap/bwrap '
  assert_contains "constrain project writes" "$profile" "owner $fixture/** wkl,"
  assert_contains "stack payload restrictions" "$profile" 'pix -> &unprivileged_userns,'
  assert_eq "limit helper capabilities" $'  capability net_admin,\n  capability sys_admin,' "$(grep '^  capability ' <<< "$profile")"
  assert_eq "no unrestricted mount rules" "" "$(grep -E '^  (mount|umount|pivot_root),' <<< "$profile")"
  if command -v apparmor_parser >/dev/null && [[ -r /sys/kernel/security/apparmor/features/domain/disconnected.path ]]; then
    assert_exit "profile parses without loading" 0 apparmor_parser -Q -K <<< "$profile"
  fi
fi
finish

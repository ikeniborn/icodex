#!/usr/bin/env bash
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$ROOT/tests/helpers.sh"
source "$ROOT/lib/core/logging.sh"
source "$ROOT/lib/binary/sandbox.sh" || exit 1

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
export ICODEX_BIN="$tmp/codex" ICODEX_HOMES_DIR="$tmp/homes"
export ICODEX_UNAME_S=Darwin
assert_exit 'macOS skips AppArmor' 1 _sandbox_host_restricted
export ICODEX_UNAME_S=Linux ICODEX_UNAME_M=x86_64
cat > "$ICODEX_BIN" <<'CLI'
#!/usr/bin/env bash
[[ "$*" == "sandbox -- /bin/true" && -d "$CODEX_HOME" ]] || exit 2
echo "$FAKE_RESULT" >&2
[[ -z "$FAKE_RESULT" ]]
CLI
chmod +x "$ICODEX_BIN"
export FAKE_RESULT=''
assert_exit 'healthy isolated CLI' 0 sandbox_probe
assert_eq 'probe removes its temporary home' "" "$(ls -A "$ICODEX_HOMES_DIR")"
export FAKE_RESULT='bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted'
assert_exit 'recognize namespace setup refusal' 1 sandbox_probe
export FAKE_RESULT='other failure'
assert_exit 'separate unrelated errors' 2 sandbox_probe

_sandbox_host_restricted() { return 1; }
_sandbox_helper_trusted() { return 0; }
old_path="$PATH"
sandbox_select_helper
assert_eq 'unrestricted hosts keep PATH' "$old_path" "$PATH"
_sandbox_host_restricted() { return 0; }
_sandbox_helper_trusted() { return 1; }
sandbox_select_helper
assert_eq 'untrusted helper is ignored' "$old_path" "$PATH"
export FAKE_RESULT='other failure'
assert_contains 'unrelated error leaves policy alone' "$(sandbox_install_check 2>&1)" 'diagnostics'
export FAKE_RESULT=''
assert_eq 'no admin action when sandbox already works' '' "$(sandbox_install_check 2>&1)"
export FAKE_RESULT='bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted'
out="$(sandbox_install_check 2>&1)"
assert_contains 'diagnose restricted hosts' "$out" 'icodex-apparmor.sh'
_sandbox_helper_trusted() { return 0; }
sandbox_select_helper
sandbox_select_helper
assert_eq 'trusted directory selected exactly once' "/opt/icodex-bwrap:$old_path" "$PATH"
finish

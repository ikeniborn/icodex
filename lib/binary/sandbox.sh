#!/usr/bin/env bash
# SHA-256 of the extracted static rust-v0.180.0 x86_64 Linux helper.
ICODEX_BWRAP_DIGEST=91a245ea678a7ae642f383a22576c3c476d0d6d3e2321a553f3ed8d4d487ed74

_sandbox_host_restricted() {
  [[ "${ICODEX_UNAME_S:-$(uname -s)}" == Linux &&
     -r /proc/sys/kernel/apparmor_restrict_unprivileged_userns &&
     "$(< /proc/sys/kernel/apparmor_restrict_unprivileged_userns)" == 1 ]]
}

_sandbox_helper_trusted() {
  local dir=/opt/icodex-bwrap gid
  [[ "${ICODEX_UNAME_M:-$(uname -m)}" == x86_64 &&
     -f "$dir/bwrap" && -x "$dir/bwrap" && ! -L "$dir/bwrap" && ! -L "$dir" &&
     ! -e "$dir/disconnected" && ! -L "$dir/disconnected" ]] || return 1
  gid="$(id -g)"
  [[ "$(stat -c %u:%g:%a /opt)" == 0:0:755 &&
     "$(stat -c %u:%g:%a "$dir")" == "0:$gid:710" &&
     "$(stat -c %u:%g:%a "$dir/bwrap")" == "0:$gid:550" &&
     "$(stat -c %u:%g:%a "$dir/profile")" == 0:0:600 ]] || return 1
  echo "$ICODEX_BWRAP_DIGEST  $dir/bwrap" | sha256sum --check --status
}

# Otherwise let Codex select a system or bundled helper.
sandbox_select_helper() {
  _sandbox_host_restricted && _sandbox_helper_trusted || return 0
  if [[ "${PATH%%:*}" != /opt/icodex-bwrap ]]; then
    export PATH="/opt/icodex-bwrap:$PATH"
  fi
}

# Probe an empty home so user configuration cannot relax the sandbox.
# Return 1 for the observed loopback denial and 2 for unrelated failures.
sandbox_probe() (
  local home output
  mkdir -p "$ICODEX_HOMES_DIR" || return 2
  home="$(mktemp -d "$ICODEX_HOMES_DIR/sandbox-check.XXXXXXXX")" || return 2
  trap 'rm -rf -- "$home"' EXIT
  if output="$(CODEX_HOME="$home" timeout 20 "$ICODEX_BIN" sandbox -- /bin/true 2>&1)"; then
    return 0
  fi
  [[ "$output" == *"bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted"* ]] || return 2
  return 1
)

sandbox_install_check() {
  _sandbox_host_restricted || return 0
  [[ -x "$ICODEX_BIN" ]] || return 0
  sandbox_select_helper
  local rc=0
  sandbox_probe || rc=$?
  case "$rc" in
    0) return 0 ;;
    1)
      if _sandbox_helper_trusted; then
        log_warn "Linux sandbox denied loopback setup with the managed helper. Check the loaded AppArmor profile."
      elif [[ "${ICODEX_UNAME_M:-$(uname -m)}" == x86_64 ]]; then
        log_warn "Linux sandbox denied loopback setup. After administrator review, run scripts/icodex-apparmor.sh trial /absolute/project. See docs/apparmor.md."
      else
        log_warn "Linux sandbox denied loopback setup. The managed AppArmor profile requires x86_64."
      fi ;;
    *) log_warn "Linux sandbox probe failed. Check Codex sandbox diagnostics before changing host policy." ;;
  esac
}

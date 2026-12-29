#!/usr/bin/env bash
# Optional Ubuntu 24.04 host setup. Run as the intended MCP user.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
repo="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
dir=/opt/icodex-bwrap
policy=/etc/apparmor.d/icodex-bwrap
# SHA-256 of the extracted static rust-v0.180.0 x86_64 Linux helper.
digest=91a245ea678a7ae642f383a22576c3c476d0d6d3e2321a553f3ed8d4d487ed74
die() { echo "icodex AppArmor: $*" >&2; exit 1; }

profile() {
  cat <<EOF
abi <abi/4.0>,
profile icodex-bwrap $dir/bwrap flags=(attach_disconnected.path=$dir/disconnected/) {
  userns,
  capability net_admin,
  capability sys_admin,
  network netlink,
  network unix dgram,
  signal,
  mount options=(rw,silent,rslave) -> /,
  mount fstype=tmpfs -> /tmp/,
  mount /tmp/newroot/ -> /tmp/newroot/,
  mount -> /newroot/,
  mount -> /newroot/**,
  mount options=(rw,silent,rprivate) -> /oldroot/,
  umount /oldroot/,
  umount /,
  pivot_root oldroot=/tmp/oldroot/ /tmp/,
  pivot_root /newroot/,
  / r,
  /** mr,
  owner $workspace/** wkl,
  /tmp/{newroot,oldroot}/ w,
  /{newroot,oldroot}/ w,
  owner /{tmp/,}{newroot,oldroot}/** w,
  # This prefix is reserved below a root-owned directory and must stay absent.
  deny $dir/disconnected/** x,
  owner $dir/disconnected/proc/[0-9]*/{uid_map,gid_map,setgroups} rw,
  # Stack Ubuntu's capability restrictions on the sandbox payload.
  /** pix -> &unprivileged_userns,
}
EOF
}

verify() {
  local gid
  gid="$(id -g)"
  [[ "$(stat -c %u:%g:%a "$dir")" == "0:$gid:710" &&
     "$(stat -c %u:%g:%a "$dir/bwrap")" == "0:$gid:550" &&
     -f "$dir/bwrap" && -x "$dir/bwrap" && ! -e "$dir/disconnected" &&
     ! -L "$dir/disconnected" ]] || die "unexpected helper ownership, mode or reserved path"
  echo "$digest  $dir/bwrap" | sha256sum -c -
  PATH="$dir:$PATH" timeout 90 bash "$repo/tests/test_mcp_live_smoke.sh" --apparmor "$workspace"
}

# Withdraw access before unloading. Never detach a profile from a running job.
withdraw() {
  sudo -n chmod 700 "$dir" || return 1
  if (( loaded )); then
    sudo -n aa-status --json | python3 -I -c '
import json, sys
processes = json.load(sys.stdin)["processes"]
if any("icodex-bwrap" in p["profile"] for group in processes.values() for p in group):
    sys.exit("Stop the sandbox processes before removing the profile.")
' || return 1
    sudo -n apparmor_parser -K -R "$dir/profile" || return 1
  fi
  if (( linked )); then
    sudo -n unlink "$policy" || return 1
  fi
  for file in profile bwrap; do
    if sudo -n test -f "$dir/$file"; then
      sudo -n unlink "$dir/$file" || return 1
    fi
  done
  sudo -n rmdir "$dir"
}

action=${1:-}
case "$action" in
  render|trial|install|verify)
    [[ $# == 2 ]] || die "expected $action /absolute/workspace"
    workspace="$(realpath -e -- "$2")"
    [[ "$workspace" == "$2" && "$workspace" =~ ^/home/[a-zA-Z0-9._-]+/[a-zA-Z0-9._/-]+$ &&
       -d "$workspace" && -O "$workspace" && -w "$workspace" ]] || die "use a canonical, owned project directory under /home"
    ;;
  remove) [[ $# == 1 ]] || die "remove takes no arguments" ;;
  *) die "usage: $0 {render|trial|install|verify} /absolute/workspace | remove" ;;
esac
if [[ "$action" == render ]]; then profile; exit 0; fi
(( EUID != 0 )) || die "run as the MCP user"
if [[ "$action" == verify ]]; then verify; exit 0; fi
[[ "$(stat -c %u:%g:%a /opt)" == 0:0:755 && "$(stat -c %u:%g:%a /etc/apparmor.d)" == 0:0:755 ]] || die "unexpected system directory ownership or mode"
loaded=0
linked=0
if [[ "$action" == remove ]]; then
  [[ "$(readlink "$policy")" == "$dir/profile" && ! -L "$dir" &&
     "$(stat -c %u "$dir")" == 0 ]] || die "no matching installation"
  linked=1
  profiles="$(sudo -n cat /sys/kernel/security/apparmor/profiles)"
  if grep -q '^icodex-bwrap ' <<< "$profiles"; then loaded=1; fi
  withdraw || die "removal incomplete; inspect $dir and $policy"
  exit 0
fi

[[ "$(uname -sm)" == 'Linux x86_64' ]] || die "this pin supports Linux x86_64 only"
[[ ! -e "$policy" && ! -L "$policy" ]] || die "profile path occupied"
gid="$(id -g)"
user="$(id -un)"
[[ "$(id -gn)" == "$user" && "$gid" != 0 &&
   "$(getent group "$gid" | cut -d: -f4)" == "" &&
   "$(getent passwd | awk -F: -v gid="$gid" '$4 == gid {print $1}')" == "$user" ]] ||
  die "expected a private primary group"
[[ "$(cat /sys/kernel/security/apparmor/features/domain/disconnected.path)" == yes ]] || die "missing disconnected path support"
[[ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns)" == 1 ]] || die "expected restricted user namespaces"
sudo -n grep -Fxq 'unprivileged_userns (enforce)' /sys/kernel/security/apparmor/profiles || die "missing Ubuntu enforcement profile"
helper="$repo/.codex-isolated/bin/codex-resources/bwrap"
[[ -x "$helper" && -f "$helper" ]] || die "run icodex --install first"
sudo -n mkdir -m 700 "$dir"
trap 'withdraw || die "cleanup incomplete; inspect $dir"' EXIT
trap 'exit 130' INT TERM HUP
sudo -n tee "$dir/bwrap" < "$helper" >/dev/null
echo "$digest  $dir/bwrap" | sudo -n sha256sum -c -
profile | sudo -n tee "$dir/profile" >/dev/null
sudo -n chmod 600 "$dir/profile"
sudo -n chgrp "$gid" "$dir" "$dir/bwrap"
sudo -n chmod 550 "$dir/bwrap"
sudo -n apparmor_parser -K -a "$dir/profile"
loaded=1
sudo -n chmod 710 "$dir"
verify
if [[ "$action" == install ]]; then
  sudo -n ln -sT "$dir/profile" "$policy"
  linked=1
  trap - EXIT
  echo "Verified and installed $policy"
fi

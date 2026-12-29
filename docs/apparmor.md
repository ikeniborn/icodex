# Linux sandbox helper for icodex MCP

Use this optional setup only on a reviewed Ubuntu 24.04 x86_64 host.
It targets Codex 0.180.0 with the pinned static Linux helper.
It covers one MCP account and one project directory per host.

On Linux hosts with the AppArmor user namespace restriction, the ordinary installer
checks the sandbox in a temporary Codex home. It runs a local no-op command.
If the probe reports a loopback denial, the installer prints a diagnostic.
It never loads policy or requests sudo. On other hosts, Codex keeps its native sandbox selection.
The Linux ARM64 helper is bundled by the installer, but the reviewed AppArmor profile is x86_64 only.

Use the ordinary installer first. A missing helper and a blocked helper require different repairs.
Consider this profile when the helper fails to configure loopback and the kernel reports AppArmor capability denials under `unprivileged_userns`.

## Scope and risks

- The helper runs as the caller. The installer sets neither setuid nor file capabilities.
  It verifies the extracted ELF digest before making the root-owned copy executable.
  The archive digest in the lockfile covers the compressed download.
- The profile attaches only to `/opt/icodex-bwrap/bwrap`.
  The private primary group can execute that copy. Any process in the group can invoke it.
  Review group membership, including directory services, before installation.
- AppArmor permits the helper to use `net_admin` and `sys_admin` during namespace setup.
  Mount rules restrict target paths. The helper can read files accessible to the account.
  Project writes require caller ownership. Additional writable roots outside the selected directory are unsupported.
- Payload execution stacks Ubuntu's `unprivileged_userns` profile.
  Verification checks the actual stacked label, zero effective capabilities, no new privileges,
  seccomp filtering, loopback-only networking, read-only enforcement and workspace boundaries.
  This setup targets network-disabled commands. Do not assume compatibility with network-enabled tasks.
- The helper needs access to namespace maps after the root changes.
  The policy uses a dedicated disconnected-path prefix under the protected installation directory.
  Keep `/opt/icodex-bwrap/disconnected` absent. Review path aliasing and the loaded
  [AppArmor policy semantics](https://manpages.ubuntu.com/manpages/noble/man5/apparmor.d.5.html)
  before deployment. The script leaves global user namespace restrictions unchanged.

## Review and trial

Use the intended MCP account with administrator authorization. Run the script without sudo.
It calls non-interactive sudo for individual host operations.
Use a trusted checkout. Review the installer and generated rules before granting authorization.

The examples use the checkout as the allowed project.
Select a canonical absolute directory that you own below your home in `/home`.
Use only letters, digits, dots, underscores, hyphens and path separators.
For a different project, substitute its absolute path consistently.

1. Confirm that the managed CLI, Code Mode host and pinned helper are installed.
   If a component is missing, run the ordinary installer.

```bash
./icodex.sh --install
```

2. Inspect the proposed profile without changing the host.

```bash
scripts/icodex-apparmor.sh render "$PWD"
```

3. Stop active sandbox jobs. Refresh sudo authorization if required.
   Run the temporary trial. The administrator script first repeats the sandbox probe.
   If that probe passes, the script exits without installing anything.
   Failures other than the recognized loopback denial stop the operation.
   On a matching denial, the trial loads the profile, runs the real MCP smoke test
   and removes the temporary installation on exit.

```bash
sudo -v
scripts/icodex-apparmor.sh trial "$PWD"
```

## Approved installation

1. After approval, install the verified helper and profile.
   Existing installation paths cause a refusal.
   The script links the profile into `/etc/apparmor.d/icodex-bwrap` only after the live checks pass.

```bash
sudo -v
scripts/icodex-apparmor.sh install "$PWD"
```

2. Restart the client connection. The managed launcher checks the protected directory,
   group, permissions, reserved path and helper digest before selecting it.
   The selection affects only the launcher process and its children.
   Keep the existing server arguments and allowed roots. For a direct smoke launch, use the following command.

```bash
./icodex.sh --mcp-server --allowed-root "$PWD"
```

3. After installation or reboot, run the check as the MCP account.
   It exercises the real App Server without an LLM call. Verify actual delegation separately.

```bash
scripts/icodex-apparmor.sh verify "$PWD"
```

## Rollback and upgrades

1. Stop the affected MCP server and its jobs. Remove any legacy client PATH override.
2. Remove only the managed installation.

```bash
sudo -v
scripts/icodex-apparmor.sh remove
```

3. If a job is still active, the script blocks new helper access and leaves the profile loaded.
   Wait for the job to finish. Repeat the removal command.
   If cleanup was interrupted before the persistent link existed, have the administrator inspect
   the loaded profile and protected directory before retrying. Preserve unrelated profiles.
4. Verify that the managed helper, profile link and loaded profile are absent.
   The original host restriction can return after removal.

The ordinary Codex updater leaves this separate administrator-managed copy unchanged.
Before changing Codex versions, review the new helper digest and policy.
Repeat the trial with an approved matching installer before replacing the host installation.

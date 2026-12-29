# icodex

Isolated bash wrapper for the [OpenAI Codex CLI](https://developers.openai.com/codex/cli),
built following the `iclaude` example. It keeps Codex fully contained inside the project:
a pinned static `codex` binary, **per-project** state, a **safe-by-default** filesystem
sandbox, and optional proxy routing — so Codex never touches your home directory or other
projects unless you ask it to.

_Russian version / Русская версия: [`docs/README.ru.md`](docs/README.ru.md)._

## Workflow boundaries

Accepted `chain/full` brainstorming has an optional interface-design pilot for a named
unresolved decision about caller obligations or module ownership. It feeds the existing
spec discussion and approval gates. The reference lives under
`.codex-isolated/skills/fix-intent/references/full-interface-design.md`; `direct` and
`chain/execute` do not use it. Its incremental benefit remains under evaluation.

New development tasks start in Flow. Enter a native skill name at the start of a Codex prompt.
Each stage stops after its result. Request the next stage explicitly when its prerequisites hold.

| Request | Purpose |
|---|---|
| `$flow-00-research` | Optional read-only problem research (Atlas): cyclic verification of a sufficient useful set of hypotheses and task formulation strictly for `$flow-01-task` (asks manual vs `--auto` if no mode flag is given; `--auto` pauses after `00` for plan approval). |
| `$flow-01-task` | Choose `Lite`/`Full`, run `dev↔master` preflight, implement and prepare an open review (asks manual vs `--auto` on direct start if no mode flag is given). |
| `icodex --flow-auto` | Optional autonomous Delivery Flow orchestrator via App Server (`--run`, `--approve`, `--resume`, `--status`, `--abort`): `[AUTO] ` prefix, mandatory pause after `00-research`, multi-task `01→02→03` + parallel read-only Pre-Prod DEV audit (`05`) + fix loop with circuit breakers and hard stop before `$flow-04-prod`. |
| `$flow-02-review` | Review the exact revision and verify fixes before DEV merge. |
| `$flow-03-dev` | Merge, deploy and accept on DEV, prepare PROD runbook (or auto-close `DEV-only`). |
| `$flow-04-prod` | Release to PROD (`direct`/`backport`), verify safely and auto-close (or set `Audit Pending`). |
| `$flow-05-audit` | Optional post-release PROD effect audit after an observation window and closure. |

For `DEV-only` scope, `$flow-03-dev` auto-closes to `Closed` after verified DEV delivery and acceptance.
For `PROD` scope without a multi-day observation window, `$flow-04-prod` auto-closes to `Closed` on `PROD: Success`.
A stage request grants no permission to push, open reviews, merge, deploy, roll back, publish or take irreversible actions.
Approve each action for its target and version. The parent checks the ledger even when hooks cannot identify skill calls.
On resume, the recorded workflow and unfinished stage apply. Ordinary replies cannot advance a stage.
If legacy state is unclear, clarify it before continuing.

For a new task, you can explicitly select direct (including `@topic`), chain or LoEn.
Use direct for bounded work. Chain requires approval and a checked intent.
After intent validation, `execute` is the default; `full` needs both a design-risk category and a named unresolved design decision.
Only full loads design and planning procedures. Use `git-workflow` to finish a chain.
It verifies the result against the current intent for execute or the linked plan for full.

The launcher disables global Superpowers and LoEn registration. Ten local Superpowers
entry points keep debugging, tests, verification and reviews available on demand.
Delegation requires explicit authorization. A user-owned skill collision requires review.
Resolve the conflicting path without deleting user content. Restart the launcher after correction.

IDD->SDD/Superpowers and LoEn are separate workflow systems.
Use `loop-start` to request a new loop or a named procedure such as `loop-status`.
The harness reads native resources on demand. A restart restores checks for an active
topic without launching a stage. A completed workspace alone stays inactive.
Operating a LoEn loop does not require `fix-intent`, `superpowers:*`, or `check-chain`.

Project instructions do not prescribe models, reasoning levels, or model-switch confirmations.

Before implementation, `direct` and `chain/execute` establish the intended result,
current behavior, impact boundaries, material unknowns, verification, and stop conditions.
The agent investigates discoverable facts and summarizes the approach. Clear authorized
work proceeds without another approval; material unresolved decisions stop dependent edits.
Research-only requests still require authorization before implementation. Evidence belongs
to the existing task page; execute retains the approved intent with Spec and Plan n/a.
The authoritative rules are in `.codex-isolated/AGENTS.md`, under implementation readiness.

### Repository topics

The [global rules](.codex-isolated/AGENTS.md#branch-workflow) direct the agent to start each topic
automatically in a sibling worktree at `../<project>-dev-<topic>`. Resume an active pair.
After a merge, start a reopened topic from the updated base in a new pair.
Use only PRs or MRs for integration. Keep the worktree throughout review.

After merge, the agent follows the [cleanup procedure](.codex-isolated/skills/git-workflow/SKILL.md#guarded-cleanup).
Before closure, it checks all local and origin `dev-*` branches and their worktrees.
Deletion requires host confirmation for the exact merged source tip and target.
The agent reports retained work and failed checks. These are agent instructions, with no background Git service.

### Verification economy

Verification evidence is tied to relevant inputs and an exact code-state fingerprint,
not to a conversation turn. Read-only and documentation-only tasks do not run code tests.
Localized changes use focused checks; shared runtime or contract changes add related
regressions and run the full suite once on the final stable state. Result review, branch
finishing, and completion reuse matching evidence while relevant inputs remain unchanged.
High-risk security, migration, concurrency, and data-integrity checks are never reduced.

## Task tracking

One canonical topic maps to `reference/tasks/<topic>`. Every Flow, direct, chain, and LoEn
task, including read-only analysis, requires that task page. Conversational explanations based only on supplied text are exempt when they involve no project investigation, change, status report, or new project conclusion. The parent agent is the
sole writer; subagents return structured evidence only. On an MCP outage, execution
may continue: an MCP outage writes redacted local delivery-spool evidence and keeps
lifecycle `completion-pending`. Task-tagged wiki pages are the only current task-status
index. Legacy repository history is archived at `reference/tasks-legacy-archive`.

Use the canonical kebab-case `<topic>` across the task page, Superpowers chain topic or
LoEn topic directory, and `dev-<topic>` branch suffix.

## How isolation works

icodex keeps Codex state in two layers:

- **Shared store** — `.codex-isolated/` holds the expensive, stable assets shared by every
  project: the pinned `codex` binary, `uv`, the vendored Superpowers plugin cache, the
  shared `auth.json`, and the tracked `config.toml` template.
- **Per-project home** — each project you launch from gets its own `CODEX_HOME` under
  `.codex-homes/<project>-<hash>/`. It symlinks the shared assets (`plugins`, `skills`,
  `rules`, hook scripts, and `auth.json`), copies the `config.toml` template, keeps the global
  `AGENTS.md` guidance in sync, and stores that project's sessions, logs, and sqlite separately
  — see [What's in a per-project home](#whats-in-a-per-project-home). The home is keyed by the
  project's git root (or working directory), so two repos never share session state — but they
  do share one login and one binary.

`.codex-homes/` is runtime state and is git-ignored.

## Setup

1. **Install the binary** (once per clone):

       ./icodex.sh --install

   Fetches the pinned `codex` binary (version + sha256 from `.codex-lockfile.json`) into
   `.codex-isolated/bin/`, and creates an `icodex` symlink in `~/.local/bin` (override with
   `ICODEX_LINK_DIR`). Put that directory on your `PATH` to run `icodex` from anywhere. An
   existing non-symlink file at the link path is never overwritten.

2. **Authenticate** (pick one):

   - Run `codex login` — writes `.codex-isolated/auth.json` (git-ignored, shared across all
     projects), or
   - Set `ICODEX_API_KEY=sk-...` in `.codex_config` (see [Configuration variables](#configuration-variables)), or
   - Export `OPENAI_API_KEY` in your shell — an ambient key always wins.

3. **Run** from any project directory:

       icodex                      # launch Codex, isolated to the current project
       icodex -- exec "..."        # everything after -- is forwarded to codex verbatim

## Commands

    ./icodex.sh                 # launch codex in the isolated environment (default)
    icodex                      # same, once ~/.local/bin is on PATH
    ./icodex.sh --full-access   # launch with the filesystem sandbox fully open (warns)
    ./icodex.sh --proxy http://p:8080 -- exec "..."   # route via proxy, forward args to codex
    ./icodex.sh --router framework-glm            # one-run model + provider preset (see below)
    ./icodex.sh --mcp-server                      # start local MCP server over stdio (see docs/mcp-server.md)
    ./icodex.sh --no-proxy      # skip the proxy for this run
    ./icodex.sh --install       # fetch the pinned binary + create the icodex symlink
    ./icodex.sh --update        # update + re-pin the codex binary only
    ./icodex.sh --clear         # remove the saved config file (.codex_config)
    ./icodex.sh --version       # icodex + codex versions
    ./icodex.sh --help          # full flag list

Anything after the first non-flag argument (or after `--`) is passed straight to `codex`.
On `--install`/`--update` the `icodex` symlink is created in `ICODEX_LINK_DIR`. `--install`
and `--update` fetch Codex and its Code Mode host. On Linux the installer also fetches
the matching `bwrap` archive and verifies its pinned checksum. The committed release
includes platform-specific checksums for Linux and macOS on x86_64 and ARM64.
A local update to a new release pins the current target only. If a different target lacks
a matching pin, installation stops before download. Use `--update` on that host to pin
its current release or supply reviewed target checksums for the same release.

On restricted Linux hosts, installation checks sandbox startup without changing system policy.
See [AppArmor setup](docs/apparmor.md) for administrator-approved installation.
The [portable Antigravity entry](icodex-mcp/mcp_config.json) keeps the existing MCP
server name and uses the default home-relative installation. See [migration steps](docs/mcp-server.md#existing-antigravity-plugin).

Run `--install` to repair a missing or non-executable pinned helper without downloading
an already installed CLI and host. `--update` checks the latest release first.
A complete installation at the pinned latest version requires no archive downloads.
When a newer release exists, `--update` reports download and installation progress. The Superpowers plugin and
skills ship through git and are updated only by maintainer scripts.

### Model routing (`--router`)

`--router <preset>` runs codex with a different model and/or model provider for one run,
without editing any config file. Presets live in `.codex-isolated/router.toml`
(git-ignored; start from the tracked `router.toml.example`):

```toml
[presets.framework-glm]
model = "ollama-glm-5-3-cloud"
model_provider = "framework_gpu"

[presets.framework-glm.providers.framework_gpu]
base_url = "https://homelab.ikeniborn.ru/v1"
env_key = "ICODEX_FRAMEWORK_EDGE_TOKEN"
wire_api = "responses"
```

The selected preset is applied as one-run `-c` overrides on the codex command line, so a
routed run never changes the per-project `config.toml` or the shared template. A preset
may reference a provider that already exists in `config.toml` (just `model` +
`model_provider`) or define/override provider parameters inline via the nested
`providers.<id>` table. Secrets stay in environment variables: `env_key` names the
variable (set it in `.codex_config`), and icodex fails the launch loudly when a provider's
`env_key` variable is unset. Without `--router`, the default model from `config.toml` is
used unchanged.

> **Framework GPU provider — multi-turn limitation (verified 2026-10-22, codex 0.163).**
> Framework's `/v1/responses` answers the first turn of a chat, then rejects the history
> replay codex sends on every later turn with
> `"input contains an unsupported field"` (`param: input`): it refuses the `status`,
> `annotations`, and `logprobs` fields inside replayed assistant items — the very fields
> Framework itself emits in its own responses. Single-turn work (`codex exec` without
> history) works fine; interactive TUI chats through `framework_gpu` fail from the
> second message on. codex has no client-side switch to strip these fields
> (`wire_api = "chat"` was removed), so the fix belongs in the Framework Responses
> adapter. Use the OpenAI provider (or another compatible endpoint) for multi-turn chat
> until then.

## Configuration variables

Settings you want on every run live in a `.codex_config` file at the project root
(git-ignored, `chmod 600`). Start from the template:

    cp .codex_config.example .codex_config
    chmod 600 .codex_config

The file holds plain `KEY=value` lines. **Only `ICODEX_`-prefixed keys are honored**, and
the file is parsed — never sourced — so values can't execute code. Precedence is **built-in
defaults < `.codex_config` < command-line flags**. Every variable below can also be set as an
ordinary environment variable.

| Variable | Effect | Default |
|----------|--------|---------|
| `ICODEX_API_KEY` | OpenAI API key → exported as `OPENAI_API_KEY` (secret; an ambient `OPENAI_API_KEY` wins) | — |
| `ICODEX_MODE` | Run profile preset — sets sandbox, approval, and managed permissions together (see [Run mode](#run-mode-icodex_mode)) | `full-ask` |
| `ICODEX_SANDBOX` | Granular override: filesystem sandbox only — `read-only`, `workspace-write`, or `danger-full-access`; takes precedence over `ICODEX_MODE` for the sandbox field | — |
| `ICODEX_APPROVAL` | Granular override: approval policy only — `untrusted`, `on-failure`, `on-request`, or `never`; takes precedence over `ICODEX_MODE` for the approval field | — |
| `ICODEX_PERMISSIONS` | Granular override: managed permission profile only — `dev-safe`, `ssh-on-request`, or `none`; takes precedence over `ICODEX_MODE` for the permissions field | — |
| `ICODEX_PROXY` | Ordered comma-separated proxy URLs; selected route exported for Codex | — |
| `ICODEX_NO_PROXY` | Comma-separated host bypass list, exported as `NO_PROXY` (e.g. `localhost,127.0.0.1,github.com`) | — |
| `ICODEX_CA_FIX` | curl TLS-trust workaround: `auto` detects an OpenSSL bundle it can't decode and routes curl via a filtered copy; `off` disables it | `auto` |
| `ICODEX_CA_BUNDLE` | Explicit CA bundle for curl/OpenSSL — exported as `CURL_CA_BUNDLE` / `SSL_CERT_FILE`; skips detection | — |
| `ICODEX_REPO` | GitHub repo the codex binary is fetched from | `openai/codex` |
| `ICODEX_LINK_DIR` | Directory for the `icodex` symlink (leading `~/` is expanded) | `~/.local/bin` |
| `ICODEX_UNAME_S` / `ICODEX_UNAME_M` | Force the release-asset platform instead of auto-detecting via `uname` | auto |

`ICODEX_NO_PROXY` is a bypass list (standard `NO_PROXY` semantics), **not** a disable switch
— to skip the proxy for a single run use the `--no-proxy` flag. `./icodex.sh --proxy <urls>`
writes `ICODEX_PROXY` into `.codex_config` (preserving other keys); `./icodex.sh --clear`
removes the file.

Proxy settings accept one URL or a comma-separated list in priority order.
Save two HTTPS candidates; icodex tries the second only if the first fails:

```bash
./icodex.sh --proxy 'https://proxy-one.example:443,https://proxy-two.example:443'
```

Alternatively, set the same value in the ignored `.codex_config`:

```ini
ICODEX_PROXY=https://proxy-one.example:443,https://proxy-two.example:443
```

Use a single HTTPS endpoint with authentication:

```bash
./icodex.sh --proxy 'https://username:password@proxy-one.example:443'
```

Use HTTPS first with an explicit HTTP fallback, or HTTP alone:

```bash
./icodex.sh --proxy 'https://proxy-one.example:443,http://proxy-two.example:8080'
./icodex.sh --proxy 'http://proxy-one.example:8080'
```

These are alternative configurations; each `--proxy` command replaces the saved list.
Use the proxy's actual TLS listener port for `https://`. Changing the scheme of a
plain HTTP listener does not enable TLS. HTTP adds no TLS protection between the
client and proxy; choose two HTTPS endpoints when both routes must protect that link.
Percent-encode reserved characters in credentials, including `@` as `%40` and commas
as `%2C`. For real credentials, edit `.codex_config` with mode 600 to avoid shell history.

Launch with the saved configuration, or bypass proxies for one invocation:

```bash
./icodex.sh
./icodex.sh --no-proxy
```

The list is saved unchanged. Spaces around entries are allowed; empty entries and
invalid URLs are rejected before saving. Encode commas inside credentials as `%2C`.
Supported schemes remain `http`, `https`, `socks4`, `socks4a`, `socks5`, and `socks5h`;
a schemeless URL uses HTTP. SOCKS support still depends on the installed Codex client.

Before network downloads or launch, icodex checks candidates sequentially. Each probe
uses an authenticated tunnel to `https://chatgpt.com/backend-api/wham/accounts/check`
without an account token. It ignores curlrc and bypass rules, verifies TLS, and has
an 8-second deadline (3 seconds to connect). HTTP 401 is expected. The first passing
candidate is selected for this invocation; later candidates are not probed.

HTTP connects directly to the proxy. HTTPS starts a dedicated foreground stunnel child
and gives Codex a local HTTP CONNECT endpoint on `127.0.0.1`. stunnel verifies the
remote certificate chain and DNS name or IP identity. This avoids exposing the HTTPS
proxy scheme to Codex WebSocket clients. Trust selection is `ICODEX_CA_BUNDLE`, then
`SSL_CERT_FILE`, then `CURL_CA_BUNDLE`, then system CA discovery. Invalid explicit
trust settings fail that HTTPS candidate; verification is never disabled.

If stunnel is missing, an interactive Linux invocation offers installation once.
Debian/Ubuntu use `apt-get` with `stunnel4`; ALT uses `apt-get` with `stunnel`;
Fedora/RHEL derivatives use `dnf`; Arch uses `pacman`; openSUSE uses `zypper`;
Alpine uses `apk`. Availability depends on enabled distribution repositories.
Installation requires explicit consent and may request sudo. Native package scripts
can run; icodex does not enable a system stunnel service or add repositories.
APT installation connects directly, ignoring proxy settings for this transaction only.
APT ignores generic, per-host, and automatic HTTP/HTTPS proxy settings through a
temporary configuration. System APT configuration remains unchanged. Other package
managers use host repository settings.
An HTTPS-only network can therefore require manual installation beforehand.
Refusal, installation failure, unsupported installation, or absent TTY skips candidates
requiring the missing executable. HTTP candidates remain available.

If every candidate fails, icodex asks whether to continue directly, with default **No**.
Only an explicit `y` or `yes` allows direct access. Empty input, EOF, refusal, or no TTY
stops the invocation. Consenting to package installation does not authorize direct launch.
Direct fallback and `--no-proxy` clear inherited HTTP/HTTPS/ALL_PROXY variables and their
lowercase variants. Saved settings and the `NO_PROXY` host bypass list remain unchanged.

Each selected stunnel belongs to one invocation. Concurrent launches have separate
stunnel processes, loopback ports, and private configuration directories. Closing one
invocation cleans up its own tunnel without stopping the others. Codex receives an
HTTP loopback proxy URL even when the remote connection uses TLS; this is expected.
Rejected tunnels are stopped before
trying the next candidate. Normal exits and handled INT/TERM clean up the owned child
and private runtime files. PII, telemetry, and profile launches retain their existing
behavior while sharing tunnel cleanup. SIGKILL and host failure cannot guarantee cleanup.
There is no live session migration or automatic direct fallback after launch.
Diagnostics identify candidate number and failure stage without printing credentials.
A passing probe does not guarantee account access or every later model connection.

> `ICODEX_IWIKI_*` keys configure the iwiki MCP server. Git bindings need
> `ICODEX_IWIKI_BASE_DIR`; PostgreSQL bindings declare `[storage] type = "postgres"`
> in the project `.iwiki.toml` and need the secret `ICODEX_IWIKI_DB_PASSWORD`.
> Optional System One shadow classification uses `ICODEX_IWIKI_SYSTEM1_SHADOW`,
> `ICODEX_IWIKI_SYSTEM1_BASE_URL` (API root ending in `/v1`), optional
> `ICODEX_IWIKI_SYSTEM1_MODEL` (alias such as `laya-iwiki`), optional
> `ICODEX_IWIKI_SYSTEM1_GUIDANCE` (advisory warning when the model disagrees with an
> explicit page type), `ICODEX_IWIKI_SYSTEM1_ASSIGN_TYPE` (types pages written without
> `type`), `ICODEX_IWIKI_SYSTEM1_DECISION_LOG` (absolute path of the private decision
> log), and secret
> `ICODEX_IWIKI_SYSTEM1_KEY` in local
> or dual mode. The wrapper forwards secrets through Codex `env_vars`, never writes
> them into `config.toml`, and leaves existing project bindings unchanged. Hosted
> streamable HTTP uses `ICODEX_IWIKI_REMOTE_URL` plus `ICODEX_IWIKI_REMOTE_TOKEN`;
> see `docs/iwiki-mcp-modes.md` for scope binding, PostgreSQL CAS, storage-specific
> tools, lint limits, and code-graph behavior.

On hosts whose curl is linked against an OpenSSL build that cannot decode every CA in the
system trust bundle (e.g. ALT Linux, whose bundle ships GOST-algorithm roots that OpenSSL
1.1.1 rejects), curl aborts the whole handshake with `x509_pubkey_decode: unsupported
algorithm` and every HTTPS call fails. codex itself is unaffected (it uses rustls with
bundled roots), but curl subprocesses are. On each run icodex detects this locally (no
network), writes a filtered, GOST-free copy of the bundle under `.codex-isolated/ca-trust/`,
and exports `CURL_CA_BUNDLE` / `SSL_CERT_FILE` so curl works again. It is idempotent (cached
by the source bundle's mtime), never edits the system trust, and is a no-op on healthy
hosts. Set `ICODEX_CA_BUNDLE` to force a specific bundle, or `ICODEX_CA_FIX=off` to disable.

### Run mode (`ICODEX_MODE`)

One preset sets the sandbox, approval policy, and managed permission profile together:

| `ICODEX_MODE` | Sandbox | Approval | Managed permissions | `.git` writable |
|---------------|---------|----------|---------------------|-----------------|
| `ro` | read-only | on-request | dev-safe | no |
| `safe` | workspace-write | on-request | dev-safe | yes |
| `full-ask` (default) | danger-full-access | on-request | ssh-on-request | yes |
| `full-auto` | danger-full-access | never (no prompts) | off | yes |

`full-auto` is the "full, no-stop" mode — equivalent to
`--dangerously-bypass-approvals-and-sandbox`. The granular keys `ICODEX_SANDBOX`,
`ICODEX_APPROVAL`, and `ICODEX_PERMISSIONS` override individual fields of the preset.

### Verifying `.git` write access

In every **writable** mode icodex grants `".git/" = "write"` under the active managed
permission profile's `:workspace_roots` table. This overrides the read-only re-mount Codex
applies to `.git/` under `workspace-write`, so `git commit` works from inside the sandbox.
That grant is what makes the difference under `workspace-write` (`safe`); under
`danger-full-access` (`full-ask` / `full-auto`) `.git` is writable through the sandbox
itself, and under `read-only` (`ro`) nothing is writable regardless of the grant.

To check the grant directly — no model, no network — run a write under the same sandbox
Codex applies, against a throwaway repo:

```bash
repo="$(mktemp -d)"; git -C "$repo" init -q
home="$(mktemp -d -p "$HOME")"
cp .codex-isolated/config.toml "$home/config.toml"
CODEX_HOME="$home" .codex-isolated/bin/codex sandbox -C "$repo" -P dev-safe --include-managed-config -- sh -c 'echo x > .git/probe && echo WROTE || echo DENIED'
rm -rf "$repo" "$home"
```

With the shipped `.git/` grant this prints `WROTE`; delete the `".git/" = "write"` line
from the `dev-safe` `:workspace_roots` table and the same command prints `DENIED`.

> **Mode precedence with `.codex_config`:** the wrapper exports each `ICODEX_*` key parsed
> from `.codex_config`, so a key pinned in the file overrides the same environment variable.
> To select a mode through the environment (e.g. `ICODEX_MODE=safe ./icodex.sh`), make sure
> that key is not set in `.codex_config`.

## Sandbox and trust

icodex is **safe by default**: every run writes the effective sandbox into the project's
`CODEX_HOME` config. The effective sandbox is resolved, lowest to highest precedence:

1. **`ICODEX_MODE` preset** — the default mode `full-ask` sets `danger-full-access`; `safe`
   and `ro` set `workspace-write` and `read-only` respectively. See [Run mode](#run-mode-icodex_mode).
2. **`ICODEX_SANDBOX`** — granular override for the sandbox field only: `read-only`,
   `workspace-write`, or `danger-full-access`. An invalid value is rejected with an error.
3. **`--full-access` flag** — forces `danger-full-access` for that single run.

`danger-full-access` grants full filesystem access; icodex always prints a warning to stderr
when it is active. icodex also **auto-trusts** the launched project in its per-project config,
so Codex does not re-prompt for trust on every run.

## What lives in git

The installer downloads release binaries on demand. The committed `.codex-lockfile.json`
pins the release and the archive checksums for Codex and the Linux sandbox helper.

- **Committed** — the curated Codex config template under `.codex-isolated/`: `AGENTS.md`,
  `AGENTS.override.md`, **`config.toml`**, `rules/default.rules`, and selected skill entries.
  The pinned Superpowers cache supplies procedures and references without global activation.
  Use `ICODEX_LOEN_MODE` to change the active loop level. See [LoEn runtime behavior](plugins/loen/README.md#runtime-enablement-in-icodex).
- **Superpowers overlay source** — `vendor/superpowers/pin` selects one immutable
  materialized cache generation, while ordered zero-fuzz patches under
  `vendor/superpowers/patches/` carry icodex's validation-first workflow changes.
  The pristine upstream skill inputs under `vendor/superpowers/reconstructed-baseline/`
  let tests reproduce the materialized skills from baseline plus patches. Vendor runs
  store the supplied immutable source revision inside the generated cache before
  publication. `scripts/vendor-superpowers.sh` validates
  required skill markers and plugin identity, publishes the complete immutable
  generation, then updates the pin atomically last. Patch drift, malformed manifests,
  ambiguous cache state, or pin traversal aborts before the active cache or per-project
  runtime wiring changes.
- **Git-ignored** — the downloaded binary (`.codex-isolated/bin/`), secrets
  (`.codex-isolated/auth.json`, `.codex_config`), and all per-project runtime state under
  `.codex-homes/` (sessions, logs, `*.sqlite`).

The `.codex-isolated/` ignore rule is a whitelist: everything is ignored except the committed
files above, so secrets and runtime churn can never be committed by accident.

> **Existing users with a custom `config.toml`:** the base `config.toml` is tracked and acts
> as a **template** — it is copied into each per-project `CODEX_HOME` on first launch. Keep
> secrets in `.codex_config` or `auth.json`, never in `config.toml`. When a vendored
> Superpowers release renames its marketplace, launch wiring migrates the old identity in
> each existing per-project `config.toml` automatically (only the single unambiguous
> superpowers marketplace/plugin table pair is renamed; anything ambiguous fails closed
> with `marketplace mismatch`).

## What's in a per-project home

When you launch `icodex`, it builds that project's home under `.codex-homes/<project>-<hash>/`.
Nothing heavy is duplicated: the home **points back** to the shared `.codex-isolated/` store
for everything that is identical across projects, and keeps **real, private copies** only of
what must differ per project.

| In the home | How it's wired | Why |
|-------------|----------------|-----|
| Skills (`skills/`) | symlink to the shared store | the bundled skills (`context-awareness`, `git-workflow`, `html-report`, `intent`, `mermaid-obsidian`) are the same everywhere, so every project sees them; Codex still manages its own built-in `.system` skills alongside them |
| Command rules (`rules/`) | symlink | the `rules/default.rules` policy that auto-approves safe commands (e.g. `git`) and blocks dangerous ones (e.g. `shutdown`) applies in every project |
| Plugins, login, hook scripts (`plugins/`, `auth.json`, `hooks/`) | symlink | one shared plugin cache, one login, one set of hook scripts for all projects |
| Global guidance (`AGENTS.md`) | copy, re-synced every launch | carries the shared `AGENTS.md` instructions; refreshed on each launch so edits to `.codex-isolated/AGENTS.md` reach existing project homes, while leaving the optional caveman block in place |
| Runtime config (`config.toml`) | copied once, then managed-region sync | each project may diverge; the block between the `# icodex:template-managed` markers (model, provider, reasoning effort, web search, `[model_providers.*]`) is re-synced from the shared template on every launch, so template edits propagate to existing homes — everything outside the markers stays per-project and is never clobbered |
| Sessions, logs, sqlite | created by Codex, per project | your history stays isolated — two repos never share session state |

Because the shared parts are symlinks, editing a skill, a rule, or the global `AGENTS.md` in
`.codex-isolated/` takes effect on the **next launch** of every project — there is no
per-project copy to update by hand. An existing home built before this wiring is converted
automatically on its next launch (the old real `skills/` directory is replaced by the symlink).

Two things stay out of the home on purpose: the `codex` **binary** (run directly from the
shared `bin/`) and the **caveman template** (rendered into `AGENTS.md` at launch only when
`ICODEX_CAVEMAN_MODE` is set — see [`docs/wiki/caveman.md`](docs/wiki/caveman.md)).

## Codex config quick guide

icodex uses two config files:

- `.codex_config` — local wrapper settings: API key, sandbox, proxy, install repo, symlink
  path. This file is git-ignored and is the right place for secrets.
- `.codex-isolated/config.toml` — the **template** for Codex runtime settings: model, sandbox,
  approvals, permissions, plugins, projects, and UI. It is copied into each project's
  `CODEX_HOME` (`.codex-homes/<id>/config.toml`) on first launch; later runs only re-manage
  `sandbox_mode` and project trust there and never clobber your edits to a project's copy —
  plus the block between the `# icodex:template-managed` markers, which is re-synced from
  the template on every launch so model/provider settings propagate to existing homes.
  Edit the template to change defaults for *all* project homes (model keys inside the
  managed region) or for *new* homes only (everything else).

Common `.codex-isolated/config.toml` keys:

| Key | Simple meaning |
|-----|----------------|
| `model` | Default model name used by Codex |
| `model_reasoning_effort` | Reasoning level, for example `low`, `medium`, `high` |
| `model_provider` | Named provider to use from `[model_providers.<name>]` |
| `sandbox_mode` | Filesystem sandbox: `read-only`, `workspace-write`, or `danger-full-access` |
| `approval_policy` | When Codex asks before commands: `untrusted`, `on-request`, `never`; `on-failure` is deprecated |
| `default_permissions` | Named managed permission profile from `[permissions.<name>]` |
| `web_search` | Web search mode used by Codex |
| `[marketplaces.*]` / `[plugins.*]` | Plugin marketplace paths and enabled plugins |
| `[features]` | Feature flags, for example `multi_agent = true` |
| `[projects."<path>"]` | Project trust settings (icodex auto-adds the launched project) |
| `[tui]` | Terminal UI settings such as the status line |

icodex passes `--dangerously-bypass-hook-trust` at launch so its vetted bundled hooks run
non-interactively. Current Codex versions do not support a persistent equivalent in TOML.

Useful launch safety presets:

```toml
# Safer everyday mode: write inside the workspace, ask on risk.
sandbox_mode = "workspace-write"
approval_policy = "on-request"
default_permissions = "dev-safe"

# Full filesystem access, but still ask on risky actions.
sandbox_mode = "danger-full-access"
approval_policy = "on-request"
default_permissions = "ssh-on-request"

# No sandbox and no approval prompts.
# Equivalent to: codex --dangerously-bypass-approvals-and-sandbox
sandbox_mode = "danger-full-access"
approval_policy = "never"
default_permissions = "ssh-on-request"
```

`default_permissions` is not the same as `sandbox_mode`. It selects one of the named managed
profiles below in the same TOML file, such as `dev-safe` or `ssh-on-request`. Those profiles
describe allowed files, denied secrets, network access, and SSH access. They matter most when
Codex runs with managed permissions or `workspace-write`.

> `sandbox_mode` in the template is the **starting** value for a new project home; on each run
> icodex re-applies the effective sandbox (see [Sandbox and trust](#sandbox-and-trust)) into
> that home's `config.toml`.

### Local MCP server (`--mcp-server`)

`./icodex.sh --mcp-server` starts a local MCP server (stdio by default, or loopback-only Streamable HTTP with `--transport http --host 127.0.0.1 --port <port>`) so any MCP-compatible harness can run Codex tasks with explicit `model`, `reasoning_effort`, `--router` presets, sandboxed shell commands (`command/exec`), code review (`review/start`), and profile orchestration (`--run-task` / `--orchestrate`). Default policy is `sandbox=read-only` capped by `--max-sandbox workspace-write`, lightweight `minimal` context profile (outside `/tmp` to preserve Linux `bwrap` sandboxing), fail-closed approval declines, and hybrid sync-with-timeout auto-promotion to async `job_id`. See [`docs/mcp-server.md`](docs/mcp-server.md) for the full tool catalog and harness config examples.

### Session search policy

Set `ICODEX_SEARCH_MODE` for ordinary launches and `ICODEX_ROUTER_SEARCH_MODE` for routed launches. Values: `inherit` (default), `native`, `framework`, `disabled`. A selected router preset's `search_mode` overrides the routed default, including explicit `inherit`. Policy stays fixed for the process.

Framework mode requires `ICODEX_SEARCH_MCP_COMMAND` (absolute installed `framework-websearch-mcp` executable), `ICODEX_SEARCH_API_URL` (full HTTPS endpoint), and `ICODEX_SEARCH_API_ENV_KEY` (token environment variable name). Credentials pass through child environment only. Search MCP calls go directly to the endpoint; PII proxy masking does not cover them. Managed modes reject competing profiles, search overrides, and reserved `framework-search` registrations. Unrelated MCP servers remain available.

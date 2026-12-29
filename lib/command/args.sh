#!/usr/bin/env bash
# Parse icodex flags; collect the rest as passthrough for codex.
ICODEX_CMD="run"
ICODEX_DISABLE_PROXY=0
ICODEX_SET_PROXY=""
ICODEX_PASSTHROUGH=()
ICODEX_FULL_ACCESS=0
ICODEX_USE_PII_PROXY_FLAG=0
ICODEX_PROFILE_TOPIC=""
ICODEX_PROFILE_TASK=""
ICODEX_ROUTER_PRESET=""
ICODEX_MCP_ARGS=()
ICODEX_FLOW_AUTO_ARGS=()

parse_args() {
  while (( $# )); do
    case "$1" in
      --proxy)
        if [[ -z "${2:-}" ]]; then log_error "--proxy requires a URL or comma-separated URLs"; return 1; fi
        ICODEX_SET_PROXY="$2"; shift 2 ;;
      --router)
        if [[ -z "${2:-}" ]]; then log_error "--router requires a preset name"; return 1; fi
        ICODEX_ROUTER_PRESET="$2"; shift 2 ;;
      --no-proxy) ICODEX_DISABLE_PROXY=1; shift ;;
      --pii-proxy) ICODEX_USE_PII_PROXY_FLAG=1; shift ;;
      --install-pii-proxy) ICODEX_CMD="install-pii-proxy"; shift ;;
      --check-pii-proxy) ICODEX_CMD="check-pii-proxy"; shift ;;
      --run-task)
        if (( $# != 3 )) || [[ -z "$2" || -z "$3" ]]; then
          log_error "--run-task requires exactly <topic> <task-id>"
          return 1
        fi
        ICODEX_CMD="profile-run-task"
        ICODEX_PROFILE_TOPIC="$2"
        ICODEX_PROFILE_TASK="$3"
        shift 3 ;;
      --orchestrate)
        if (( $# != 2 )) || [[ -z "$2" ]]; then
          log_error "--orchestrate requires exactly <topic>"
          return 1
        fi
        ICODEX_CMD="profile-orchestrate"
        ICODEX_PROFILE_TOPIC="$2"
        shift 2 ;;
      --mcp-server)
        ICODEX_CMD="mcp-server"
        shift
        ICODEX_MCP_ARGS=("$@")
        break ;;
      --flow-auto)
        ICODEX_CMD="flow-auto"
        shift
        ICODEX_FLOW_AUTO_ARGS=("$@")
        break ;;
      --full-access) ICODEX_FULL_ACCESS=1; shift ;;
      --clear)    ICODEX_CMD="clear";   shift ;;
      --update)   ICODEX_CMD="update";  shift ;;
      --install)  ICODEX_CMD="install"; shift ;;
      --version)  ICODEX_CMD="version"; shift ;;
      --help|-h)  ICODEX_CMD="help";    shift ;;
      --)         shift; ICODEX_PASSTHROUGH+=("$@"); break ;;
      *)          ICODEX_PASSTHROUGH+=("$@"); break ;;
    esac
  done
}

print_help() {
  cat <<'EOF'
icodex — isolated wrapper for OpenAI Codex CLI

Usage: icodex [icodex-flags] [-- codex-args...]

icodex flags:
  --proxy <urls>  Save ordered comma-separated proxy URLs; HTTPS uses managed stunnel
  --router <preset>
                  Run codex with the model + provider from one preset in
                  .codex-isolated/router.toml, applied as one-run -c overrides
                  (config files are not modified); without it the default model
                  from config.toml is used
  --no-proxy      Disable the proxy for this run (ICODEX_NO_PROXY is the host
                  bypass list, NOT a disable switch)
  --pii-proxy     Enable local PII/secrets masking proxy for this run
  --install-pii-proxy
                  Install/update PII proxy runtime and optional NLP models
  --check-pii-proxy
                  Show PII proxy installation and runtime status
  --run-task <topic> <task-id>
                  Run one explicitly routed task through Codex App Server
  --orchestrate <topic>
                  Run routed tasks from local orchestration state
  --mcp-server [mcp-flags...]
                  Start local MCP server for harness/CLI access to icodex
                  (stdio by default; supports --transport http, --max-sandbox,
                  --default-context, --allowed-root; run --mcp-server --help)
  --flow-auto [flow-auto-flags...]
                  Run Delivery Flow `--auto` orchestrator (pauses after 00-research
                  for plan approval, then executes 01->02->03->DEV audit->fix loop
                  with hard stop before 04-prod; supports --run, --approve, --resume,
                  --status, --abort; run --flow-auto --help)
  --full-access   Escalate sandbox to danger-full-access for this run (prints a warning)
  --clear         Remove the saved config file (.codex_config)
  --update        Update codex binary to latest, re-pin lockfile
  --install       Install codex binary per lockfile (no launch)
  --version       Print icodex + codex versions
  --help, -h      Show this help

Persistent settings: copy .codex_config.example to .codex_config (ICODEX_* keys).
  ICODEX_MODE selects a run profile: ro | safe | full-ask (default) | full-auto.
  ICODEX_USE_PII_PROXY=true enables PII proxy by default.
  ICODEX_PII_ENGINE selects rules | nlp.
Precedence: defaults < .codex_config < flags.
Anything after the first non-flag (or after --) is passed to codex verbatim.
EOF
}

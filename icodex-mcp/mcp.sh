#!/usr/bin/env bash
# Launch the local icodex MCP server with FD-3 stdout isolation and per-instance
# runtime isolation for PII proxy / Langfuse helper files.

_mcp_args_have_codex_bin() {
  local arg
  for arg in ${ICODEX_MCP_ARGS[@]+"${ICODEX_MCP_ARGS[@]}"}; do
    case "$arg" in
      --codex-bin|--codex-bin=*) return 0 ;;
    esac
  done
  return 1
}

_mcp_args_quick_info() {
  local arg
  for arg in ${ICODEX_MCP_ARGS[@]+"${ICODEX_MCP_ARGS[@]}"}; do
    case "$arg" in
      --help|-h|--version) return 0 ;;
    esac
  done
  return 1
}

_mcp_server_cleanup() {
  [[ "${mcp_cleanup_done:-false}" == "false" ]] || return 0
  mcp_cleanup_done=true
  if [[ "${pii_started:-false}" == "true" ]]; then
    stop_pii_proxy_server
  fi
  if declare -F proxy_cleanup >/dev/null 2>&1; then
    proxy_cleanup
  fi
  if declare -F telemetry_cleanup >/dev/null 2>&1; then
    telemetry_cleanup || true
  fi
  if [[ -n "${mcp_runtime_dir:-}" && -d "${mcp_runtime_dir:-}" ]]; then
    rm -rf "$mcp_runtime_dir" 2>/dev/null || true
  fi
}

_mcp_server_signal() {
  signal_status="$1"
  local signal_name="$2"
  if [[ -n "${child_pid:-}" ]]; then
    _launch_signal_child "$child_pid" "$signal_name"
  fi
}

run_mcp_server_quick() {
  if { : >&3; } 2>/dev/null; then
    exec python3 "$ICODEX_ROOT/icodex-mcp/server.py" ${ICODEX_MCP_ARGS[@]+"${ICODEX_MCP_ARGS[@]}"} >&3 3>&-
  else
    exec python3 "$ICODEX_ROOT/icodex-mcp/server.py" ${ICODEX_MCP_ARGS[@]+"${ICODEX_MCP_ARGS[@]}"}
  fi
}

run_mcp_server() {
  local child_pid="" rc=0 signal_status=0
  local pii_started=false mcp_cleanup_done=false
  local mcp_runtime_dir=""
  local old_exit old_int old_term

  mcp_runtime_dir="$(mktemp -d "${TMPDIR:-/tmp}/icodex-mcp-runtime.XXXXXX")" || {
    log_error "cannot create MCP runtime directory"
    return 1
  }

  # Isolate helper PID/log/state files per MCP server instance to avoid
  # multi-harness collisions. CODEX_HOME remains under $ICODEX_HOMES_DIR/_mcp/
  # (never /tmp) so Linux bwrap sandboxing stays intact.
  ICODEX_PII_PROXY_PID_DIR="$mcp_runtime_dir/pii-proxy-pid"
  ICODEX_PII_PROXY_PID_FILE="$ICODEX_PII_PROXY_PID_DIR/session.pid"
  ICODEX_PII_PROXY_LOG_DIR="$mcp_runtime_dir/pii-proxy-logs"
  _TELEMETRY_LANGFUSE_CAPTURE_PID_FILE="$mcp_runtime_dir/langfuse-capture.pid"
  _TELEMETRY_LANGFUSE_CAPTURE_STATE_FILE="$mcp_runtime_dir/langfuse-capture.state"
  _TELEMETRY_LANGFUSE_CAPTURE_PROVIDER_URL_FILE="$mcp_runtime_dir/langfuse-capture-provider.url"
  export ICODEX_MCP_RUNTIME_DIR="$mcp_runtime_dir"

  old_exit="$(trap -p EXIT)"; old_int="$(trap -p INT)"; old_term="$(trap -p TERM)"
  trap '_mcp_server_cleanup' EXIT
  trap '_mcp_server_signal 130 INT' INT
  trap '_mcp_server_signal 143 TERM' TERM

  if ! _mcp_args_have_codex_bin; then
    if [[ ! -x "$ICODEX_BIN" ]]; then
      install_ensure || rc=$?
    fi
    sandbox_select_helper
  fi

  ICODEX_USE_PII_PROXY_RESOLVED=false
  if (( rc == 0 )) && [[ "${ICODEX_USE_PII_PROXY:-false}" == "true" || "${ICODEX_USE_PII_PROXY_FLAG:-0}" == "1" ]]; then
    ICODEX_USE_PII_PROXY_RESOLVED=true
    if validate_pii_config && detect_pii_proxy && {
      if { : >&3; } 2>/dev/null; then
        start_pii_proxy_server 3>&-
      else
        start_pii_proxy_server
      fi
    }; then
      pii_started=true
      export ICODEX_APP_SERVER_OPENAI_BASE_URL="http://127.0.0.1:${PII_PROXY_ACTIVE_PORT}/v1"
    else
      log_error "failed to start isolated PII proxy for MCP server"
      rc=1
    fi
  fi

  export ICODEX_ROOT ICODEX_SHARED_DIR ICODEX_HOMES_DIR ICODEX_BIN
  if (( signal_status != 0 )); then
    rc="$signal_status"
  fi

  if (( rc == 0 )); then
    if { : >&3; } 2>/dev/null; then
      python3 "$ICODEX_ROOT/icodex-mcp/server.py" ${ICODEX_MCP_ARGS[@]+"${ICODEX_MCP_ARGS[@]}"} <&0 >&3 3>&- &
    else
      python3 "$ICODEX_ROOT/icodex-mcp/server.py" ${ICODEX_MCP_ARGS[@]+"${ICODEX_MCP_ARGS[@]}"} <&0 &
    fi
    child_pid="$!"
    wait "$child_pid" || rc=$?
    if (( signal_status != 0 )); then
      rc="$signal_status"
    fi
  fi

  _mcp_server_cleanup
  trap - EXIT INT TERM
  eval "$old_exit"; eval "$old_int"; eval "$old_term"
  return "$rc"
}

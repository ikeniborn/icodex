#!/usr/bin/env bash
# Dispatch Delivery Flow `--flow-auto` through the Python App Server orchestrator.

_flow_auto_needs_binary() {
  local arg
  for arg in "${ICODEX_FLOW_AUTO_ARGS[@]}"; do
    case "$arg" in
      --status|--abort|--start|--advance|--controller-only|--dry-run|--help|-h)
        return 1 ;;
    esac
  done
  return 0
}

run_flow_auto_dispatch() {
  local child_pid="" rc=0 signal_status=0
  local pii_started=false cleanup_done=false
  local old_exit old_int old_term
  local -a py_args=(
    "$ICODEX_ROOT/lib/flow_auto/autopilot.py"
    --target-root "$ICODEX_PROJECT_ROOT"
    --codex-home "$CODEX_HOME"
  )
  if _flow_auto_needs_binary && [[ -n "${ICODEX_BIN:-}" ]]; then
    py_args+=(--binary "$ICODEX_BIN")
  fi
  py_args+=(${ICODEX_FLOW_AUTO_ARGS[@]+"${ICODEX_FLOW_AUTO_ARGS[@]}"})

  _flow_auto_cleanup() {
    [[ "$cleanup_done" == "false" ]] || return 0
    cleanup_done=true
    if declare -F proxy_cleanup >/dev/null; then proxy_cleanup; fi
    if [[ "$pii_started" == "true" ]]; then
      stop_pii_proxy_server
    fi
    if declare -F telemetry_cleanup >/dev/null 2>&1; then
      telemetry_cleanup || true
    fi
  }

  _flow_auto_signal() {
    signal_status="$1"
    local signal_name="$2"
    if [[ -n "$child_pid" ]]; then
      _launch_signal_child "$child_pid" "$signal_name"
    fi
  }

  old_exit="$(trap -p EXIT)"; old_int="$(trap -p INT)"; old_term="$(trap -p TERM)"
  trap '_flow_auto_cleanup' EXIT
  trap '_flow_auto_signal 130 INT' INT
  trap '_flow_auto_signal 143 TERM' TERM

  if _flow_auto_needs_binary && [[ "${ICODEX_USE_PII_PROXY_RESOLVED:-false}" == "true" ]]; then
    if ! start_pii_proxy_server; then
      _flow_auto_cleanup
      trap - EXIT INT TERM
      eval "$old_exit"; eval "$old_int"; eval "$old_term"
      return 1
    fi
    pii_started=true
    export ICODEX_APP_SERVER_OPENAI_BASE_URL="http://127.0.0.1:${PII_PROXY_ACTIVE_PORT}/v1"
  fi

  python3 -B "${py_args[@]}" <&0 &
  child_pid="$!"
  wait "$child_pid" || rc=$?
  if (( signal_status != 0 )); then
    rc="$signal_status"
  fi
  _flow_auto_cleanup
  trap - EXIT INT TERM
  eval "$old_exit"; eval "$old_int"; eval "$old_term"
  return "$rc"
}

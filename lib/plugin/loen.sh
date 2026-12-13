#!/usr/bin/env bash
# The harness dispatches native LoEn hooks. Disable the old global registration.

_loen_cache_dir() {
  python3 "$ICODEX_SHARED_DIR/hooks/loen-dispatch.py" --plugin-root
}

_loen_remove_section() { # <config> <header>
  local config="$1" header="$2" tmp
  tmp="$(mktemp)"
  awk -v header="$header" '
    /^\[/ { skip = ($0 == header) }
    !skip { print }
  ' "$config" > "$tmp"
  cmp -s "$tmp" "$config" || cat "$tmp" > "$config"
  rm -f "$tmp"
}

ensure_loen_wiring() {
  local config="$ICODEX_HOME_DIR/config.toml"
  if [[ ! -f "$config" ]]; then
    log_error "missing $config - cannot configure LoEn"
    return 2
  fi
  _loen_remove_section "$config" '[marketplaces.ikeniborn]'
  _loen_remove_section "$config" '[plugins."loen@ikeniborn"]'
  printf '[plugins."loen@ikeniborn"]\nenabled = false\n' >> "$config"
  CODEX_HOME="$ICODEX_HOME_DIR" python3 "$ICODEX_SHARED_DIR/hooks/loen-dispatch.py" --probe
}

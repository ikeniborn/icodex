#!/usr/bin/env bash
# Ensure the pinned codex binary is present & verified.
# A matching stamp allows independent repair of the pinned Linux helper.

# --- Seams (overridable in tests) ---

# Serialize the selected route to curl stdin. Never expose credentials in argv.
_download_proxy_url() {
  (( ${ICODEX_DISABLE_PROXY:-0} == 0 )) || return 0
  local active="${ICODEX_PROXY_ACTIVE-${ICODEX_PROXY:-}}"
  [[ "$active" != *,* ]] || { log_error "proxy list must be selected before downloading"; return 1; }
  printf '%s' "$active"
}

_curl_proxy_config() {
  local active
  active="$(_download_proxy_url)" || return 1
  [[ -n "$active" ]] || return 0
  active="${active//\\/\\\\}"
  active="${active//\"/\\\"}"
  printf 'proxy = "%s"\n' "$active"
}

# Wget reads proxy credentials from its child environment, not -e arguments.
_proxy_wget() (
  local active
  active="$(_download_proxy_url)" || return 1
  if [[ -n "$active" ]]; then
    export https_proxy="$active" http_proxy="$active"
  fi
  wget "$@"
)

_download() { # <url> <dest> [show_progress]
  local config
  config="$(_curl_proxy_config)" || return 1
  if (( ${3:-0} )); then
    curl -q --config - -fL --progress-bar "$1" -o "$2" <<< "$config" && return 0
  else
    curl -q --config - -fsSL "$1" -o "$2" <<< "$config" && return 0
  fi
  command -v wget >/dev/null 2>&1 || return 1
  if (( ${3:-0} )); then
    _proxy_wget -q --show-progress -O "$2" "$1"
  else
    _proxy_wget -q -O "$2" "$1"
  fi
}

_resolve_latest() {
  local api="https://api.github.com/repos/$ICODEX_REPO/releases/latest" body config
  config="$(_curl_proxy_config)" || return 1
  if ! body="$(curl -q --config - -fsSL "$api" <<< "$config")"; then
    command -v wget >/dev/null 2>&1 || return 1
    body="$(_proxy_wget -qO- "$api")" || return 1
  fi
  printf '%s\n' "$body" | sed -n 's/.*"tag_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -1
}

_release_url() { # <tag> <asset>
  printf 'https://github.com/%s/releases/download/%s/%s\n' "$ICODEX_REPO" "$1" "$2"
}

_uv_source_bin() {
  command -v uv 2>/dev/null || true
}

_install_uv_from_network() { # <dest_dir>
  local dest_dir="$1" installer
  mkdir -p "$dest_dir"
  installer="$(mktemp)"
  if ! _download "https://astral.sh/uv/install.sh" "$installer" 0; then
    rm -f "$installer"
    return 1
  fi
  UV_INSTALL_DIR="$dest_dir" sh "$installer"
  rm -f "$installer"
  [[ -x "$dest_dir/uv" ]]
}

# Export UV_BIN for the launched codex/plugins. The path is deterministic
# ($ICODEX_SHARED_DIR/bin/uv), recomputed every run, so nothing is persisted to
# .codex_config — an absolute path there would only go stale if the project moves.
_export_uv_bin() { # <uv_bin>
  export UV_BIN="$1"
}

_export_shared_bin_path() {
  local bin_dir="$ICODEX_SHARED_DIR/bin"
  case ":${PATH:-}:" in
    *":$bin_dir:"*) ;;
    *) export PATH="$bin_dir${PATH:+:$PATH}" ;;
  esac
}

_ensure_managed_tool() { # <name>
  local name="$1" source="$ICODEX_ROOT/lib/binary/shims/$1" target="$ICODEX_SHARED_DIR/bin/$1" tmp module_dir
  if [[ ! -f "$source" ]]; then
    module_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    source="$module_dir/shims/$name"
  fi
  [[ -f "$source" ]] || { log_error "helper tool shim missing: $source"; return 1; }
  mkdir -p "$(dirname "$target")"
  if [[ -e "$target" ]] && ! grep -qF "managed by icodex helper-tools" "$target" 2>/dev/null; then
    return 0
  fi
  tmp="$(mktemp)"
  cp "$source" "$tmp" || { rm -f "$tmp"; return 1; }
  chmod +x "$tmp"
  if [[ -f "$target" ]] && cmp -s "$tmp" "$target"; then
    rm -f "$tmp"
  else
    mv -f "$tmp" "$target"
  fi
}

ensure_cli_tools() {
  _ensure_managed_tool tree || return 1
  _ensure_managed_tool rg || return 1
  _export_shared_bin_path
}

ensure_uv_dependency() {
  local target="$ICODEX_SHARED_DIR/bin/uv" source
  if [[ -x "$target" ]]; then
    _export_uv_bin "$target"
    return 0
  fi

  source="$(_uv_source_bin)"
  mkdir -p "$ICODEX_SHARED_DIR/bin"
  if [[ -n "$source" && -x "$source" ]]; then
    cp "$source" "$target" || return 1
    chmod +x "$target"
  else
    log_info "installing uv dependency..."
    if ! _install_uv_from_network "$ICODEX_SHARED_DIR/bin"; then
      log_error "uv dependency install failed"
      return 1
    fi
  fi

  _export_uv_bin "$target"
}

_extract_release_binary() { # <tarball> <archive-name-pattern> <name> <destination> [fallback-pattern]
  local tarball="$1" pattern="$2" name="$3" destination="$4" fallback_pattern="${5:-}" tmpd found install_tmp
  tmpd="$(mktemp -d)"
  if ! tar -xzf "$tarball" -C "$tmpd"; then
    log_error "failed to extract $tarball"; rm -rf "$tmpd"; return 1
  fi
  if [[ -n "$fallback_pattern" ]]; then
    found="$(find "$tmpd" -type f \( -name "$pattern" -o -name "$fallback_pattern" \) | head -1)"
  else
    found="$(find "$tmpd" -type f -name "$pattern" | head -1)"
  fi
  if [[ -z "$found" ]]; then
    log_error "$name binary not found inside archive"; rm -rf "$tmpd"; return 1
  fi
  mkdir -p "$(dirname "$destination")"
  install_tmp="$(dirname "$destination")/.${name}.new.$$"
  if ! cp "$found" "$install_tmp"; then
    log_error "failed to stage $name binary at $install_tmp"
    rm -f "$install_tmp"; rm -rf "$tmpd"; return 1
  fi
  if ! chmod +x "$install_tmp"; then
    log_error "failed to mark $name binary executable: $install_tmp"
    rm -f "$install_tmp"; rm -rf "$tmpd"; return 1
  fi
  if ! mv -f "$install_tmp" "$destination"; then
    log_error "failed to replace $name binary at $destination"
    rm -f "$install_tmp"; rm -rf "$tmpd"; return 1
  fi
  rm -rf "$tmpd"
  return 0
}

_extract_codex() {
  local asset
  asset="$(detect_asset)" || return 1
  _extract_release_binary "$1" codex codex "$ICODEX_BIN" "${asset%.tar.gz}"
}

_extract_code_mode_host() {
  _extract_release_binary "$1" 'codex-code-mode-host-*' code-mode-host "$ICODEX_SHARED_DIR/bin/codex-code-mode-host"
}

# Return the digest for the lockfile. Only an update accepts a new digest.
_install_bwrap() (
  local tag="$1" asset="${2/#codex-/bwrap-}" expected="$3" destination="$4" tarball sha
  tarball="$(mktemp)" || return 1
  trap 'rm -f "$tarball"' EXIT
  log_info "downloading $asset from $tag..."
  if ! _download "$(_release_url "$tag" "$asset")" "$tarball"; then
    log_error "cannot download $asset for the Linux sandbox; retry --install or check the release"
    return 1
  fi
  sha="$(_sha256 < "$tarball")" || return 1
  if [[ -n "$expected" && "$expected" != "$sha" ]]; then
    log_error "bwrap sha256 mismatch for $asset"
    return 1
  fi
  _extract_release_binary "$tarball" "${asset%.tar.gz}" bwrap "$destination" || return 1
  printf '%s\n' "$sha"
)

# install_ensure [--update]
install_ensure() {
  local update=0
  [[ "${1:-}" == "--update" ]] && update=1

  local asset host_asset host_bin
  asset="$(detect_asset)" || return 1
  host_asset="$(detect_code_mode_host_asset)" || return 1
  host_bin="$ICODEX_SHARED_DIR/bin/codex-code-mode-host"
  local want_version want_sha pinned_asset suffix=""
  pinned_asset="$(lockfile_get "$ICODEX_LOCKFILE" asset 2>/dev/null || true)"
  if [[ -n "$pinned_asset" && "$pinned_asset" != "$asset" ]]; then
    suffix="${asset#codex-}"
    suffix="${suffix%.tar.gz}"
    suffix="_${suffix//-/_}"
  fi
  want_version="$(lockfile_get "$ICODEX_LOCKFILE" version 2>/dev/null || true)"
  want_sha="$(lockfile_get "$ICODEX_LOCKFILE" "sha256$suffix" 2>/dev/null || true)"

  local bwrap_sha="" helper="$ICODEX_SHARED_DIR/bin/codex-resources/bwrap"
  if [[ "$asset" == *-linux-musl.tar.gz ]]; then
    if [[ -d "$helper" ]]; then
      log_error "expected an executable file at $helper, found a directory"
      return 1
    fi
    bwrap_sha="$(lockfile_get "$ICODEX_LOCKFILE" "bwrap_sha256$suffix" 2>/dev/null || true)"
  fi

  local tag="$want_version"
  if (( update )) || [[ -z "$tag" ]]; then
    (( update )) && log_info "resolving latest codex release..."
    tag="$(_resolve_latest)" || { log_error "cannot resolve latest codex release"; return 1; }
  fi
  [[ -n "$tag" ]] || { log_error "no codex version pinned and latest unresolved"; return 1; }

  # Never reuse the primary platform's checksum for a different archive.
  local missing_pin=0
  if [[ -n "$suffix" && ( -z "$want_sha" || ( "$asset" == *-linux-musl.tar.gz && -z "$bwrap_sha" ) ) ]]; then
    missing_pin=1
    if (( ! update )); then
      log_error "missing release checksum for $asset. Run --update to pin this platform."
      return 1
    fi
  fi

  # Repair a pinned helper independently, including on an unchanged --update.
  if (( ! missing_pin )) && [[ -x "$ICODEX_BIN" && -x "$host_bin" && -f "$ICODEX_STAMP" &&
        "$tag" == "$want_version" && "$(cat "$ICODEX_STAMP")" == "$tag" ]]; then
    if [[ -n "$bwrap_sha" && ! -x "$helper" ]]; then
      _install_bwrap "$tag" "$asset" "$bwrap_sha" "$helper" >/dev/null || return 1
    elif (( update )); then
      log_info "codex already at latest $tag; skipping download"
    fi
    return 0
  fi

  local url host_url tarball host_tarball sha
  url="$(_release_url "$tag" "$asset")"
  host_url="$(_release_url "$tag" "$host_asset")"
  tarball="$(mktemp)"
  host_tarball="$(mktemp)"
  (( update )) && log_info "downloading $asset from $tag..."
  if ! _download "$url" "$tarball" "$update"; then
    log_error "download failed: $url"
    log_error "manual: fetch $asset from https://github.com/$ICODEX_REPO/releases/tag/$tag"
    rm -f "$tarball" "$host_tarball"; return 1
  fi
  (( update )) && log_info "downloading $host_asset from $tag..."
  if ! _download "$host_url" "$host_tarball" "$update"; then
    log_error "download failed: $host_url"
    log_error "manual: fetch $host_asset from https://github.com/$ICODEX_REPO/releases/tag/$tag"
    rm -f "$tarball" "$host_tarball"; return 1
  fi
  (( update )) && log_info "verifying sha256..."
  sha="$(_sha256 < "$tarball")"

  if (( ! update )) && [[ -n "$want_sha" && "$want_sha" != "$sha" ]]; then
    log_error "sha256 mismatch (tamper guard): pinned '$want_sha' got '$sha'"
    rm -f "$tarball" "$host_tarball"; return 1
  fi

  # Keep the old helper until both release binaries have installed successfully.
  local staged_helper=""
  if [[ "$asset" == *-linux-musl.tar.gz ]] && [[ -n "$bwrap_sha" || "$update" == 1 ]]; then
    (( update )) && bwrap_sha=""
    if ! mkdir -p "${helper%/*}" || ! staged_helper="$(mktemp "$helper.XXXXXX")"; then
      rm -f "$tarball" "$host_tarball"; return 1
    fi
    if ! bwrap_sha="$(_install_bwrap "$tag" "$asset" "$bwrap_sha" "$staged_helper")"; then
      rm -f "$tarball" "$host_tarball" "$staged_helper"; return 1
    fi
  fi

  (( update )) && log_info "extracting codex binary..."
  if ! _extract_codex "$tarball"; then
    rm -f "$tarball" "$host_tarball" "$staged_helper"; return 1
  fi
  (( update )) && log_info "extracting code-mode host..."
  if ! _extract_code_mode_host "$host_tarball"; then
    rm -f "$tarball" "$host_tarball" "$staged_helper"; return 1
  fi
  if [[ -n "$staged_helper" ]] && ! mv -f "$staged_helper" "$helper"; then
    rm -f "$tarball" "$host_tarball" "$staged_helper"; return 1
  fi
  printf '%s\n' "$tag" > "$ICODEX_STAMP"
  rm -f "$tarball" "$host_tarball"

  if (( update )); then
    log_info "writing lockfile..."
    lockfile_write "$ICODEX_LOCKFILE" "$tag" "$asset" "$sha" "$bwrap_sha"
    log_info "pinned codex $tag (sha256 $sha)"
  fi
  return 0
}

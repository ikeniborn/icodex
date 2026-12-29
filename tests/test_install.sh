#!/usr/bin/env bash
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$ROOT/tests/helpers.sh"
source "$ROOT/lib/core/logging.sh"
source "$ROOT/lib/core/init.sh"
source "$ROOT/lib/config/env.sh"
source "$ROOT/lib/binary/detect.sh"
source "$ROOT/lib/binary/lockfile.sh"

ICODEX_UNAME_S="Linux"; ICODEX_UNAME_M="x86_64"

setup_case() {
  tmp="$(mktemp -d)"
  ICODEX_ROOT="$tmp"
  ICODEX_HOME_DIR="$tmp/.codex-isolated"
  ICODEX_SHARED_DIR="$ICODEX_HOME_DIR"   # in tests the home IS the shared store
  ICODEX_BIN="$ICODEX_HOME_DIR/bin/codex"
  ICODEX_STAMP="$ICODEX_HOME_DIR/bin/.codex-version"
  ICODEX_LOCKFILE="$tmp/.codex-lockfile.json"
  ICODEX_CONFIG="$tmp/.codex_config"
  ICODEX_REPO="openai/codex"
  mkdir -p "$ICODEX_HOME_DIR/bin"
  _sha256() { if command -v sha256sum >/dev/null 2>&1; then sha256sum|awk '{print $1}'; else shasum -a 256|awk '{print $1}'; fi; }
  # Build a fixture archive containing executable CLI and Code Mode host binaries.
  local stage="$tmp/stage"; mkdir -p "$stage"
  printf '#!/bin/sh\necho codex-fixture 0.0.0\n' > "$stage/codex"; chmod +x "$stage/codex"
  printf '#!/bin/sh\necho host-fixture 0.0.0\n' > "$stage/codex-code-mode-host-x86_64-unknown-linux-musl"; chmod +x "$stage/codex-code-mode-host-x86_64-unknown-linux-musl"
  printf '#!/bin/sh\necho bwrap-fixture\n' > "$stage/bwrap-x86_64-unknown-linux-musl"
  BWRAP_TAR="$tmp/bwrap.tar.gz"
  tar -czf "$BWRAP_TAR" -C "$stage" bwrap-x86_64-unknown-linux-musl
  BWRAP_SHA="$(_sha256 < "$BWRAP_TAR")"
  FIXTURE_TAR="$tmp/fixture.tar.gz"
  tar -czf "$FIXTURE_TAR" -C "$stage" codex codex-code-mode-host-x86_64-unknown-linux-musl
  FIXTURE_SHA="$(_sha256 < "$FIXTURE_TAR")"
  DL_CALLS=0
}

source "$ROOT/lib/binary/install.sh"

_download_fixture() {
  DL_CALLS=$((DL_CALLS+1))
  echo "$1" >> "$tmp/urls"
  if [[ "$1" == */bwrap-* ]]; then
    cp "$BWRAP_TAR" "$2"
  else
    cp "$FIXTURE_TAR" "$2"
  fi
}

# _curl_proxy_args emits "--proxy <url>" only when a proxy is set and not disabled
unset ICODEX_DISABLE_PROXY
out="$(ICODEX_PROXY='http://p:8080' _curl_proxy_config | tr '\n' ' ')"
assert_eq "proxy args when set"     'proxy = "http://p:8080" ' "$out"

out="$(ICODEX_PROXY='http://p:8080' ICODEX_DISABLE_PROXY=1 _curl_proxy_config | tr '\n' ' ')"
assert_eq "no args when disabled"   "" "$out"

out="$(unset ICODEX_PROXY; _curl_proxy_config | tr '\n' ' ')"
assert_eq "no args when unset"      "" "$out"

# --- uv dependency: copied into the permanent icodex install dir; UV_BIN exported, nothing persisted ---
setup_case
UV_FIXTURE="$tmp/source-uv"
printf '#!/bin/sh\necho uv-fixture\n' > "$UV_FIXTURE"; chmod +x "$UV_FIXTURE"
_uv_source_bin() { printf '%s\n' "$UV_FIXTURE"; }
_install_uv_from_network() { return 99; }
unset UV_BIN
assert_exit "uv dependency installed" 0 ensure_uv_dependency
assert_exit "uv installed in isolated bin" 0 test -x "$ICODEX_HOME_DIR/bin/uv"
assert_eq "UV_BIN exported to isolated path" "$ICODEX_HOME_DIR/bin/uv" "${UV_BIN:-}"
assert_eq "uv path not persisted to config" "0" "$(grep -c '^CODEX_UV_BIN=' "$ICODEX_CONFIG" 2>/dev/null || echo 0)"
rm -rf "$tmp"

# --- helper tools: tree and rg shims are installed into the shared bin dir ---
setup_case
mkdir -p "$tmp/project/src" "$tmp/project/node_modules/pkg"
printf 'alpha\n' > "$tmp/project/src/a.txt"
printf 'beta\n' > "$tmp/project/node_modules/pkg/b.txt"
old_path="$PATH"
PATH="/usr/bin:/bin"
assert_exit "helper tools installed" 0 ensure_cli_tools
assert_exit "tree installed in isolated bin" 0 test -x "$ICODEX_HOME_DIR/bin/tree"
assert_exit "rg installed in isolated bin" 0 test -x "$ICODEX_HOME_DIR/bin/rg"
assert_eq "helper bin prepended to PATH" "$ICODEX_HOME_DIR/bin" "${PATH%%:*}"
assert_eq "rg resolves from helper bin" "$ICODEX_HOME_DIR/bin/rg" "$(command -v rg)"
assert_contains "rg version supported" "$(rg --version)" "ripgrep 0.0.0-icodex-shim"
tree_out="$(tree -L 1 "$tmp/project")"
assert_contains "tree fallback lists src" "$tree_out" "src"
files_out="$(cd "$tmp/project" && rg --files -g '!*node_modules*' | sort)"
assert_eq "rg --files honors exclude glob" "src/a.txt" "$files_out"
search_out="$(cd "$tmp/project" && rg alpha src)"
assert_contains "rg fallback searches file contents" "$search_out" "src/a.txt:1:alpha"
PATH="$old_path"
rm -rf "$tmp"

# --- Case A: clean install with matching pinned sha succeeds ---
setup_case
_download() { DL_CALLS=$((DL_CALLS+1)); cp "$FIXTURE_TAR" "$2"; }   # offline seam
lockfile_write "$ICODEX_LOCKFILE" "rust-v9.9.9" "codex-x86_64-unknown-linux-musl.tar.gz" "$FIXTURE_SHA"
assert_exit "install succeeds" 0 install_ensure
assert_exit "binary installed & executable" 0 test -x "$ICODEX_BIN"
assert_exit "code-mode host installed & executable" 0 test -x "$ICODEX_HOME_DIR/bin/codex-code-mode-host"
assert_eq   "stamp == pinned tag" "rust-v9.9.9" "$(cat "$ICODEX_STAMP")"
rm -rf "$tmp"

# --- Case B: idempotent — second call does not re-download ---
setup_case
_download() { DL_CALLS=$((DL_CALLS+1)); cp "$FIXTURE_TAR" "$2"; }
lockfile_write "$ICODEX_LOCKFILE" "rust-v9.9.9" "codex-x86_64-unknown-linux-musl.tar.gz" "$FIXTURE_SHA"
install_ensure >/dev/null 2>&1
before="$DL_CALLS"
install_ensure >/dev/null 2>&1
assert_eq "no second download" "$before" "$DL_CALLS"
rm -rf "$tmp"

# --- Case B2: a missing host repairs an otherwise complete pinned install ---
setup_case
_download() { DL_CALLS=$((DL_CALLS+1)); cp "$FIXTURE_TAR" "$2"; }
lockfile_write "$ICODEX_LOCKFILE" "rust-v9.9.9" "codex-x86_64-unknown-linux-musl.tar.gz" "$FIXTURE_SHA"
install_ensure >/dev/null 2>&1
rm -f "$ICODEX_HOME_DIR/bin/codex-code-mode-host"
before="$DL_CALLS"
assert_exit "missing host triggers repair" 0 install_ensure
assert_exit "missing host is restored" 0 test -x "$ICODEX_HOME_DIR/bin/codex-code-mode-host"
assert_eq "repair downloads CLI and host" "$((before + 2))" "$DL_CALLS"
rm -rf "$tmp"

# A pinned Linux installation can repair the helper without replacing Codex.
setup_case
_download() { _download_fixture "$@"; }
lockfile_write "$ICODEX_LOCKFILE" "rust-v0.180.0" "$(detect_asset)" "$FIXTURE_SHA" "$BWRAP_SHA"
helper="$ICODEX_SHARED_DIR/bin/codex-resources/bwrap"
assert_exit "pinned Linux install" 0 install_ensure
assert_exit "bundled bwrap installed" 0 test -x "$helper"
assert_contains "same release helper" "$(cat "$tmp/urls")" "rust-v0.180.0/bwrap-x86_64-unknown-linux-musl.tar.gz"
: > "$tmp/urls"
chmod -x "$helper"
assert_exit "repair non-executable bwrap" 0 install_ensure
assert_exit "helper executable after repair" 0 test -x "$helper"
assert_exit "repaired install reusable" 0 install_ensure
assert_eq "only one repair download" 1 "$(wc -l < "$tmp/urls")"
rm -f "$helper"
lockfile_write "$ICODEX_LOCKFILE" "rust-v0.180.0" "$(detect_asset)" "$FIXTURE_SHA" "bad"
assert_exit "reject wrong bwrap checksum" 1 install_ensure
assert_exit "rejected helper not installed" 1 test -e "$helper"
_download() { return 1; }
assert_exit "repair reports unavailable archive" 1 install_ensure
assert_exit "CLI retained on repair failure" 0 test -x "$ICODEX_BIN"
mkdir "$helper"
assert_exit "directory is not an executable helper" 1 install_ensure
rm -rf "$tmp"

# --- Case C: sha mismatch stops install (tamper guard) ---
setup_case
_download() { DL_CALLS=$((DL_CALLS+1)); cp "$FIXTURE_TAR" "$2"; }
lockfile_write "$ICODEX_LOCKFILE" "rust-v9.9.9" "codex-x86_64-unknown-linux-musl.tar.gz" "deadbeef_wrong_sha"
assert_exit "mismatch -> non-zero" 1 install_ensure
assert_exit "binary NOT installed" 1 test -x "$ICODEX_BIN"
rm -rf "$tmp"

# --- Case D: --update resolves latest, installs, and rewrites the lockfile pin ---
setup_case
_download() { _download_fixture "$@"; }
_resolve_latest() { echo "rust-v1.2.3"; }
assert_exit "update installs" 0 install_ensure --update
assert_exit "update binary present" 0 test -x "$ICODEX_BIN"
assert_eq "update stamp" "rust-v1.2.3" "$(cat "$ICODEX_STAMP")"
assert_eq "update lockfile version" "rust-v1.2.3" "$(lockfile_get "$ICODEX_LOCKFILE" version)"
assert_eq "update lockfile sha" "$FIXTURE_SHA" "$(lockfile_get "$ICODEX_LOCKFILE" sha256)"
assert_eq "update pins Linux helper" "$BWRAP_SHA" "$(lockfile_get "$ICODEX_LOCKFILE" bwrap_sha256)"
assert_exit "update installs helper" 0 test -x "$ICODEX_SHARED_DIR/bin/codex-resources/bwrap"
assert_eq "update lockfile asset" "codex-x86_64-unknown-linux-musl.tar.gz" "$(lockfile_get "$ICODEX_LOCKFILE" asset)"
rm -rf "$tmp"

setup_case
ICODEX_UNAME_S=Darwin
assert_exit "Darwin update" 0 install_ensure --update
assert_eq "Darwin skips bwrap" 2 "$DL_CALLS"
assert_eq "Darwin omits bwrap checksum" "" "$(lockfile_get "$ICODEX_LOCKFILE" bwrap_sha256)"
ICODEX_UNAME_S=Linux
rm -rf "$tmp"

# A failed CLI update must not pair the old CLI with a new helper.
setup_case
mkdir -p "$ICODEX_SHARED_DIR/bin/codex-resources"
helper="$ICODEX_SHARED_DIR/bin/codex-resources/bwrap"
echo previous > "$helper"
_extract_codex() { return 1; }
assert_exit "CLI failure aborts update" 1 install_ensure --update
assert_eq "failed update keeps previous helper" previous "$(cat "$helper")"
source "$ROOT/lib/binary/install.sh"
rm -rf "$tmp"

# --- Case D2: --update accepts a new sha instead of comparing against the old pin ---
setup_case
_download() { _download_fixture "$@"; }
_resolve_latest() { echo "rust-v1.2.3"; }
lockfile_write "$ICODEX_LOCKFILE" "rust-v0.9.0" "codex-x86_64-unknown-linux-musl.tar.gz" "old_sha"
assert_exit "update ignores old sha pin" 0 install_ensure --update
assert_eq "update rewrites old sha" "$FIXTURE_SHA" "$(lockfile_get "$ICODEX_LOCKFILE" sha256)"
rm -rf "$tmp"

# --- Case D3: --update prints visible progress stages ---
setup_case
_download() { _download_fixture "$@"; }
_resolve_latest() { echo "rust-v1.2.3"; }
out="$(install_ensure --update 2>&1)"
assert_contains "update logs resolve" "$out" "resolving latest codex release"
assert_contains "update logs download" "$out" "downloading codex-x86_64-unknown-linux-musl.tar.gz"
assert_contains "update logs host download" "$out" "downloading codex-code-mode-host-x86_64-unknown-linux-musl.tar.gz"
assert_contains "update logs verify" "$out" "verifying sha256"
assert_contains "update logs extract" "$out" "extracting codex binary"
assert_contains "update logs lockfile" "$out" "writing lockfile"
rm -rf "$tmp"

# --- Case D3b: --update skips download when latest is already installed ---
setup_case
printf '0\n' > "$tmp/resolve-count"
printf '0\n' > "$tmp/download-count"
_bump_count() { local path="$1" n; n="$(cat "$path")"; printf '%s\n' "$((n+1))" > "$path"; }
_download() { _bump_count "$tmp/download-count"; cp "$FIXTURE_TAR" "$2"; }
_resolve_latest() { _bump_count "$tmp/resolve-count"; echo "rust-v1.2.3"; }
printf '#!/bin/sh\necho codex-fixture 0.0.0\n' > "$ICODEX_BIN"; chmod +x "$ICODEX_BIN"
printf '#!/bin/sh\necho host-fixture 0.0.0\n' > "$ICODEX_HOME_DIR/bin/codex-code-mode-host"; chmod +x "$ICODEX_HOME_DIR/bin/codex-code-mode-host"
printf '%s\n' "rust-v1.2.3" > "$ICODEX_STAMP"
lockfile_write "$ICODEX_LOCKFILE" "rust-v1.2.3" "codex-x86_64-unknown-linux-musl.tar.gz" "old_sha"
out="$(install_ensure --update 2>&1)"
update_rc=$?
assert_eq "unchanged update exits zero" "0" "$update_rc"
assert_eq "unchanged update resolves latest once" "1" "$(cat "$tmp/resolve-count")"
assert_eq "unchanged update skips download" "0" "$(cat "$tmp/download-count")"
assert_eq "unchanged update keeps old sha" "old_sha" "$(lockfile_get "$ICODEX_LOCKFILE" sha256)"
assert_contains "unchanged update logs skip" "$out" "codex already at latest rust-v1.2.3"
unset -f _bump_count
rm -rf "$tmp"

# --- Case D4: failed binary replacement stops update before stamp/lockfile rewrite ---
setup_case
_download() { DL_CALLS=$((DL_CALLS+1)); command cp "$FIXTURE_TAR" "$2"; }
_resolve_latest() { echo "rust-v1.2.3"; }
printf '#!/bin/sh\necho old-codex\n' > "$ICODEX_BIN"; chmod +x "$ICODEX_BIN"
printf '%s\n' "rust-v0.9.0" > "$ICODEX_STAMP"
lockfile_write "$ICODEX_LOCKFILE" "rust-v0.9.0" "codex-x86_64-unknown-linux-musl.tar.gz" "old_sha"
cp() { return 1; }
assert_exit "update fails if binary replacement fails" 1 install_ensure --update
unset -f cp
assert_eq "failed update keeps old stamp" "rust-v0.9.0" "$(cat "$ICODEX_STAMP")"
assert_eq "failed update keeps old lockfile sha" "old_sha" "$(lockfile_get "$ICODEX_LOCKFILE" sha256)"
rm -rf "$tmp"

# --- Case E: empty pinned sha = trust-on-first-use (no mismatch, installs) ---
setup_case
_download() { DL_CALLS=$((DL_CALLS+1)); cp "$FIXTURE_TAR" "$2"; }
lockfile_write "$ICODEX_LOCKFILE" "rust-v9.9.9" "codex-x86_64-unknown-linux-musl.tar.gz" ""
assert_exit "empty sha trust-on-first-use" 0 install_ensure
assert_exit "empty sha binary present" 0 test -x "$ICODEX_BIN"
rm -rf "$tmp"

# Earlier cases stubbed the _download/_resolve_latest seams; re-source to restore
# the real functions, then stub curl/wget as shell functions to drive the
# curl-primary / wget-fallback branches offline. Not run in a subshell so the
# PASS/FAIL counters aggregate; curl/wget stubs are unset at the end.
source "$ROOT/lib/binary/install.sh"

# The selected effective URL reaches curl stdin, never argv or a list.
setup_case
ICODEX_PROXY='http://first:1,http://second:2'
ICODEX_PROXY_ACTIVE='http://test:secret@localhost:1234'
curl() { printf '%s\n' "$@" > "$tmp/argv"; cat > "$tmp/stdin"; }
_download https://example/x "$tmp/out" 0
assert_contains 'selected proxy in curl config' "$(cat "$tmp/stdin")" 'localhost:1234'
assert_eq 'credentials absent from argv' 0 "$(grep -c secret "$tmp/argv" || true)"
assert_eq 'list absent from config' 0 "$(grep -c first "$tmp/stdin" || true)"
unset ICODEX_PROXY_ACTIVE ICODEX_PROXY
rm -rf "$tmp"

# --- _download: curl is primary; wget is not touched when curl succeeds ---
setup_case
curl() { local p="" d=""; for a in "$@"; do [[ "$p" == "-o" ]] && d="$a"; p="$a"; done; printf 'via-curl\n' > "$d"; }
wget() { echo "wget must not run when curl succeeds" >&2; return 1; }
assert_exit "curl success path"    0 _download "https://example/x" "$tmp/c.bin" 0
assert_eq   "dest written by curl"  "via-curl" "$(cat "$tmp/c.bin" 2>/dev/null)"
rm -rf "$tmp"

# --- _download: wget fallback when curl aborts (e.g. GOST CA decode failure) ---
setup_case
curl() { return 35; }   # simulate TLS x509_pubkey_decode abort
wget() { local p="" d=""; for a in "$@"; do [[ "$p" == "-O" ]] && d="$a"; p="$a"; done; printf 'via-wget\n' > "$d"; }
assert_exit "wget fallback on curl failure"   0 _download "https://example/x" "$tmp/w.bin" 0
assert_eq   "dest written by wget fallback"    "via-wget" "$(cat "$tmp/w.bin" 2>/dev/null)"
rm -rf "$tmp"

# --- _resolve_latest: same curl->wget fallback ---
setup_case
curl() { return 35; }
wget() { printf '{"tag_name":"rust-v7.7.7"}\n'; }
assert_eq "_resolve_latest wget fallback" "rust-v7.7.7" "$(_resolve_latest)"
rm -rf "$tmp"
unset -f curl wget

# --- Legacy releases store both executables under their platform asset names ---
setup_case
cp "$tmp/stage/codex" "$tmp/stage/codex-x86_64-unknown-linux-musl"
FLAT_FIXTURE_TAR="$tmp/flat-fixture.tar.gz"
tar -czf "$FLAT_FIXTURE_TAR" -C "$tmp/stage" codex-x86_64-unknown-linux-musl codex-code-mode-host-x86_64-unknown-linux-musl
assert_exit "flat codex asset extracts" 0 _extract_codex "$FLAT_FIXTURE_TAR"
assert_exit "flat host asset extracts" 0 _extract_code_mode_host "$FLAT_FIXTURE_TAR"
assert_exit "flat codex binary installed" 0 test -x "$ICODEX_BIN"
assert_exit "flat host binary installed" 0 test -x "$ICODEX_HOME_DIR/bin/codex-code-mode-host"
rm -rf "$tmp"

# A flat lockfile can pin one release for multiple supported targets.
setup_case
_download() { _download_fixture "$@"; }
ICODEX_UNAME_S=Darwin
ICODEX_UNAME_M=arm64
cp "$tmp/stage/codex" "$tmp/stage/codex-aarch64-apple-darwin"
tar -czf "$FIXTURE_TAR" -C "$tmp/stage" codex-aarch64-apple-darwin codex-code-mode-host-x86_64-unknown-linux-musl
FIXTURE_SHA="$(_sha256 < "$FIXTURE_TAR")"
cat > "$ICODEX_LOCKFILE" <<PINS
{
  "version": "rust-v0.180.0",
  "asset": "codex-x86_64-unknown-linux-musl.tar.gz",
  "sha256": "wrong_platform",
  "sha256_aarch64_apple_darwin": "$FIXTURE_SHA"
}
PINS
assert_exit "Darwin uses its own digest and flat filename" 0 install_ensure
assert_exit "Darwin CLI installed" 0 test -x "$ICODEX_BIN"
rm -rf "$tmp"

setup_case
ICODEX_UNAME_S=Linux
cp "$tmp/stage/bwrap-x86_64-unknown-linux-musl" "$tmp/stage/bwrap-aarch64-unknown-linux-musl"
tar -czf "$BWRAP_TAR" -C "$tmp/stage" bwrap-aarch64-unknown-linux-musl
BWRAP_SHA="$(_sha256 < "$BWRAP_TAR")"
cat > "$ICODEX_LOCKFILE" <<PINS
{
  "version": "rust-v0.180.0",
  "asset": "codex-x86_64-unknown-linux-musl.tar.gz",
  "sha256": "wrong_platform",
  "bwrap_sha256": "wrong_helper",
  "sha256_aarch64_unknown_linux_musl": "$FIXTURE_SHA",
  "bwrap_sha256_aarch64_unknown_linux_musl": "$BWRAP_SHA"
}
PINS
assert_exit "Linux ARM selects both matching pins" 0 install_ensure
assert_exit "Linux ARM helper installed" 0 test -x "$ICODEX_SHARED_DIR/bin/codex-resources/bwrap"
rm -rf "$tmp"

setup_case
lockfile_write "$ICODEX_LOCKFILE" "rust-v0.180.0" "codex-x86_64-unknown-linux-musl.tar.gz" "$FIXTURE_SHA"
assert_exit "missing foreign pin fails closed" 1 install_ensure
assert_eq "no download on missing platform pin" 0 "$DL_CALLS"
rm -rf "$tmp"

finish

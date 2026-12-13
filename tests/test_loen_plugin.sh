#!/usr/bin/env bash
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$ROOT/tests/helpers.sh"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

assert_exit "vendor script exists" 0 test -f "$ROOT/scripts/vendor-loen.sh"
assert_exit "loen adapter exists" 0 test -f "$ROOT/lib/plugin/loen.sh"

version="$(python3 - "$ROOT/plugins/loen/.codex-plugin/plugin.json" <<'PY'
import json
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
print(data["version"])
PY
)"
assert_eq "source manifest version used by integration" "0.2.0" "$version"

repo="$tmp/repo"
mkdir -p "$repo/scripts" "$repo/plugins" "$repo/.codex-isolated/plugins/cache"
cp "$ROOT/scripts/vendor-loen.sh" "$repo/scripts/vendor-loen.sh" 2>/dev/null || true
cp -R "$ROOT/plugins/loen" "$repo/plugins/loen"
mkdir -p "$repo/.codex-isolated/plugins/cache/iclaude/loen/0.5.1"
mkdir -p "$repo/.codex-isolated/plugins/cache/icodex-local/loen/0.1.0"
mkdir -p "$repo/.codex-isolated/plugins/cache/ikeniborn/loen/0.1.0"

vendor_log="$tmp/vendor.log"
vendor_code=0
( cd "$repo" && bash scripts/vendor-loen.sh ) >"$vendor_log" 2>&1 || vendor_code=$?
assert_eq "vendor command exits zero" "0" "$vendor_code"

cache="$repo/.codex-isolated/plugins/cache/ikeniborn/loen/$version"
manifest="$cache/.codex-plugin/plugin.json"
assert_exit "canonical loen cache created" 0 test -d "$cache"
assert_exit "legacy iclaude loen cache removed" 1 test -d "$repo/.codex-isolated/plugins/cache/iclaude/loen"
assert_exit "legacy icodex-local loen cache removed" 1 test -d "$repo/.codex-isolated/plugins/cache/icodex-local/loen"
assert_exit "stale ikeniborn loen version removed" 1 test -d "$repo/.codex-isolated/plugins/cache/ikeniborn/loen/0.1.0"
assert_exit "vendored cache has codex manifest" 0 test -f "$manifest"
for required in skills hooks agents assets docs; do
  assert_exit "vendored cache preserves $required" 0 test -e "$cache/$required"
done
assert_exit "generated pycache stripped" 1 test -d "$cache/hooks/__pycache__"
assert_eq "generated pyc stripped" "0" "$(find "$cache" -name '*.pyc' | wc -l | tr -d ' ')"
assert_eq "nested git dirs stripped" "0" "$(find "$cache" -name .git -type d | wc -l | tr -d ' ')"
assert_eq "nested gitignore files stripped" "0" "$(find "$cache" -name .gitignore | wc -l | tr -d ' ')"
assert_contains "vendor log names canonical cache" "$(cat "$vendor_log")" ".codex-isolated/plugins/cache/ikeniborn/loen/$version"

vendored_summary="$(python3 - "$manifest" <<'PY'
import json
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
print(data.get("name", ""))
print(data.get("version", ""))
print(data.get("skills", ""))
print(data.get("hooks", ""))
print(data.get("agents", ""))
print(data.get("assets", ""))
print(data.get("interface", {}).get("displayName", ""))
print(data.get("author", {}).get("name", ""))
print(data.get("interface", {}).get("developerName", ""))
PY
)"
assert_eq "vendored manifest name" "loen" "$(sed -n '1p' <<<"$vendored_summary")"
assert_eq "vendored manifest version" "$version" "$(sed -n '2p' <<<"$vendored_summary")"
assert_eq "vendored manifest skills path" "./skills/" "$(sed -n '3p' <<<"$vendored_summary")"
assert_eq "vendored manifest hooks path" "./hooks/hooks.json" "$(sed -n '4p' <<<"$vendored_summary")"
assert_eq "vendored manifest agents path" "./agents/" "$(sed -n '5p' <<<"$vendored_summary")"
assert_eq "vendored manifest assets path" "./assets/" "$(sed -n '6p' <<<"$vendored_summary")"
assert_eq "vendored manifest display name" "LoEn" "$(sed -n '7p' <<<"$vendored_summary")"
assert_eq "vendored manifest author" "ikeniborn" "$(sed -n '8p' <<<"$vendored_summary")"
assert_eq "vendored manifest developer" "ikeniborn" "$(sed -n '9p' <<<"$vendored_summary")"

export ICODEX_ROOT="$tmp/runtime"
export ICODEX_SHARED_DIR="$ICODEX_ROOT/.codex-isolated"
export ICODEX_HOME_DIR="$ICODEX_ROOT/.codex-homes/demo"
export ICODEX_BIN="$ICODEX_SHARED_DIR/bin/codex"
mkdir -p "$ICODEX_SHARED_DIR/plugins/cache/ikeniborn/loen" "$ICODEX_SHARED_DIR/bin" "$ICODEX_HOME_DIR"
cp -R "$cache" "$ICODEX_SHARED_DIR/plugins/cache/ikeniborn/loen/$version"
touch "$ICODEX_BIN"
chmod +x "$ICODEX_BIN"

cat > "$ICODEX_HOME_DIR/config.toml" <<'EOF_CONFIG'
[marketplaces.openai-curated]
source_type = "local"
source = "/keep/openai-curated"

[plugins."superpowers@openai-curated"]
enabled = true
EOF_CONFIG

if [[ -f "$ROOT/lib/plugin/loen.sh" ]]; then
  source "$ROOT/lib/plugin/loen.sh"
fi


mkdir -p "$ICODEX_SHARED_DIR/hooks"
cp "$ROOT/.codex-isolated/hooks/loen-dispatch.py" "$ICODEX_SHARED_DIR/hooks/"
cp "$ROOT/.codex-isolated/hooks.json" "$ICODEX_HOME_DIR/"
cd "$tmp" || exit 1
unset ICODEX_LOEN_MODE LOEN_MODE
cfg="$ICODEX_HOME_DIR/config.toml"
printf '\n[plugins."loen@ikeniborn"]\nenabled = true\n' >> "$cfg"
assert_exit "upgrade global registration" 0 ensure_loen_wiring
assert_eq "no default mode exported" "" "${LOEN_MODE:-}"
assert_contains "other marketplace preserved" "$(cat "$cfg")" 'source = "/keep/openai-curated"'
assert_contains "LoEn disabled globally" "$(grep -A1 -F '[plugins."loen@ikeniborn"]' "$cfg")" "enabled = false"
before="$(cat "$cfg")"
for mode in advisory enforce strict off; do
  export ICODEX_LOEN_MODE="$mode"
  assert_exit "inactive probe in $mode" 0 ensure_loen_wiring
  assert_eq "no mode exported in $mode" "" "${LOEN_MODE:-}"
  assert_eq "settings unchanged in $mode" "$before" "$(cat "$cfg")"
done

mkdir -p docs/loen/demo
printf 'topic: demo\nstatus: active\n' > docs/loen/demo/loop.yaml
assert_exit "explicit off conflicts with active loop" 2 ensure_loen_wiring
unset ICODEX_LOEN_MODE
assert_exit "automatic activation" 0 ensure_loen_wiring
rm -rf "$ICODEX_SHARED_DIR/plugins/cache/ikeniborn/loen"
assert_exit "active probe requires local resources" 2 ensure_loen_wiring
assert_eq "missing cache leaves config untouched" "$before" "$(cat "$cfg")"

finish

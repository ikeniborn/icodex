#!/usr/bin/env bash
# Wire the git-vendored Superpowers plugin into config.toml at launch.
#
# The committed artifact is path-portable: the marketplace `source` must resolve
# to a valid path on every host and is rewritten here from $ICODEX_ROOT. Codex
# validates the source on every launch, so this runs on the default (launch) path.

# Resolve only vendor/superpowers/pin; this function is shared by runtime and tests.
_superpowers_validate_generation() { # <cache> <generation>
  python3 - "$1/.codex-plugin/plugin.json" "$1/.icodex-vendor-provenance.json" "$2" <<'PY' 2>/dev/null
import json
import re
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        manifest = json.load(handle)
except (OSError, ValueError):
    raise SystemExit(2)
try:
    with open(sys.argv[2], encoding="utf-8") as handle:
        provenance = json.load(handle)
except (OSError, ValueError):
    raise SystemExit(1)

if not isinstance(manifest, dict) or manifest.get("name") != "superpowers":
    raise SystemExit(2)
if not isinstance(provenance, dict):
    raise SystemExit(1)
status = provenance.get("status")
if status == "legacy-unverified-cache-generation":
    valid = provenance.get("cache_generation") == sys.argv[3] and provenance.get("source_ref") is None
elif status == "verified-immutable-source-ref":
    valid = bool(re.fullmatch(r"[0-9a-f]{7,64}", provenance.get("source_ref", "")))
else:
    valid = False
if not valid:
    raise SystemExit(1)
PY
}

_superpowers_pinned_cache_dir() {
  local pin="$ICODEX_ROOT/vendor/superpowers/pin" rel cache
  [[ -f "$pin" ]] || { log_error "superpowers pin missing: $pin"; return 1; }
  [[ "$(wc -l < "$pin" | tr -d ' ')" == 1 ]] || { log_error "superpowers pin malformed: expected one line"; return 1; }
  IFS= read -r rel < "$pin"
  [[ "$rel" =~ ^[A-Za-z0-9._-]+/superpowers/[A-Za-z0-9._-]+$ ]] || { log_error "superpowers pin malformed: $rel"; return 1; }
  local marketplace _plugin generation
  IFS=/ read -r marketplace _plugin generation <<< "$rel"
  [[ "$marketplace" != "." && "$marketplace" != ".." && "$generation" != "." && "$generation" != ".." ]] || {
    log_error "superpowers pin malformed: traversal segment"
    return 1
  }
  cache="$ICODEX_SHARED_DIR/plugins/cache/$rel"
  [[ -d "$cache" && -f "$cache/.codex-plugin/plugin.json" ]] || { log_error "superpowers pinned cache missing: $cache"; return 1; }
  local validation_code=0
  _superpowers_validate_generation "$cache" "$generation" || validation_code=$?
  if [[ "$validation_code" -eq 2 ]]; then
    log_error "superpowers plugin manifest invalid"
    return 1
  elif [[ "$validation_code" -ne 0 ]]; then
    log_error "superpowers generation provenance invalid"
    return 1
  fi
  printf '%s\n' "$cache"
}

# Derive the marketplace name from the cache path: …/cache/<mkt>/superpowers/<ver>
_superpowers_marketplace_name() { # <cache_dir>
  basename "$(dirname "$(dirname "$1")")"
}

_superpowers_marketplace_root() { # <mkt>
  printf '%s/tmp/marketplaces/%s\n' "$ICODEX_HOME_DIR" "$1"
}

_write_superpowers_marketplace_manifest() { # <root> <mkt>
  local root="$1" mkt="$2"
  mkdir -p "$root/.agents/plugins"
  cat > "$root/.agents/plugins/marketplace.json" <<EOF
{
  "name": "$mkt",
  "interface": {
    "displayName": "icodex local"
  },
  "plugins": [
    {
      "name": "superpowers",
      "source": {
        "source": "local",
        "path": "./plugins/superpowers"
      },
      "policy": {
        "installation": "AVAILABLE",
        "authentication": "ON_INSTALL",
        "products": [
          "CODEX"
        ]
      },
      "category": "Developer Tools"
    }
  ]
}
EOF
  cp "$root/.agents/plugins/marketplace.json" "$root/.agents/plugins/api_marketplace.json"
}

_ensure_superpowers_marketplace_root() { # <cache_dir> <mkt>
  local cache="$1" mkt="$2" root plugin_link
  root="$(_superpowers_marketplace_root "$mkt")"
  plugin_link="$root/plugins/superpowers"

  mkdir -p "$root/plugins"
  if [[ -e "$plugin_link" || -L "$plugin_link" ]]; then
    rm -rf "$plugin_link"
  fi
  ln -s "$cache" "$plugin_link"
  _write_superpowers_marketplace_manifest "$root" "$mkt"
  printf '%s\n' "$root"
}

_ensure_superpowers_skill_links() {
  local root="$ICODEX_HOME_DIR/skills" shared="$ICODEX_SHARED_DIR/skills"
  local cache="$1" link name target generation entry
  local legacy="$ICODEX_SHARED_DIR/plugins/cache/openai-curated/superpowers"
  if [[ -L "$root" ]]; then
    if [[ "$(readlink "$root")" != "$shared" ]]; then
      log_error "skill directory collision: $root"
      return 1
    fi
    rm -f "$root" || return 1
  fi
  mkdir -p "$root" || return 1

  # Previous versions linked every skill from a pinned cache. Only unlink
  # matching names from this installation's current or known old generations.
  for link in "$root"/*; do
    [[ -L "$link" ]] || continue
    name="${link##*/}"
    target="$(readlink "$link")"
    generation="${target%/skills/"$name"}"
    [[ "$generation" != "$target" ]] || continue
    if [[ "$generation" == "$cache" || "$generation" == "$ICODEX_SHARED_DIR/plugins/cache/superpowers-dev/superpowers/6.0.3" ]]; then
      rm -f "$link" || return 1
    elif [[ "$generation" == "$legacy/${generation##*/}" ]]; then
      case "${generation##*/}" in
        11c74d6b|1e285826|2f1a8948|3fdeeb49|bd2122cb|d6169bef)
          rm -f "$link" || return 1 ;;
      esac
    fi
  done

  [[ "$root" != "$shared" && -d "$shared" ]] || return 0
  for entry in "$shared"/* "$shared"/.[!.]*; do
    [[ -e "$entry" || -L "$entry" ]] || continue
    link="$root/${entry##*/}"
    if [[ -L "$link" && "$(readlink "$link")" == "$entry" ]]; then
      continue
    fi
    if [[ -e "$link" || -L "$link" ]]; then
      [[ "${entry##*/}" != .system ]] || continue
      log_error "skill collision: $link"
      return 1
    fi
    ln -s "$entry" "$link" || return 1
  done
}

_superpowers_config_tool() { # <validate|rewrite|migrate> <config> <marketplace> [source]
  python3 - "$@" <<'PY' 2>/dev/null
import json
import re
import sys

mode, path, marketplace = sys.argv[1:4]
source = sys.argv[4] if mode == "rewrite" else None
with open(path, encoding="utf-8") as handle:
    lines = handle.readlines()


def parse_header(line):
    match = re.match(r"^\s*(\[\[|\[)(.*?)(\]\]|\])\s*(?:#.*)?$", line.rstrip("\r\n"))
    if not match:
        return None
    opener, body, closer = match.groups()
    is_array = opener == "[["
    if (opener, closer) not in (("[", "]"), ("[[", "]]")):
        return None
    keys = []
    token = ""
    quote = None
    escaped = False
    for char in body:
        if quote:
            token += char
            if quote == '"' and escaped:
                escaped = False
            elif quote == '"' and char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in "\"'":
            quote = char
            token += char
        elif char == ".":
            keys.append(token.strip())
            token = ""
        else:
            token += char
    if quote:
        return None
    keys.append(token.strip())
    decoded = []
    for key in keys:
        if re.match(r"^[A-Za-z0-9_-]+$", key):
            decoded.append(key)
        elif len(key) >= 2 and key[0] == key[-1] == '"':
            try:
                decoded.append(json.loads(key))
            except (TypeError, ValueError):
                return None
        elif len(key) >= 2 and key[0] == key[-1] == "'":
            decoded.append(key[1:-1])
        else:
            return None
    return tuple(decoded), is_array


def closes_multiline(line, delimiter):
    start = 0
    while True:
        index = line.find(delimiter, start)
        if index < 0:
            return False
        backslashes = len(line[:index]) - len(line[:index].rstrip("\\"))
        if delimiter == "'''" or backslashes % 2 == 0:
            return True
        start = index + 1


def starts_multiline(line):
    quote = None
    escaped = False
    index = 0
    while index < len(line):
        if quote:
            if quote == '"' and escaped:
                escaped = False
            elif quote == '"' and line[index] == "\\":
                escaped = True
            elif line[index] == quote:
                quote = None
        elif line.startswith('"""', index) or line.startswith("'''", index):
            delimiter = line[index:index + 3]
            remainder = line[index + 3:]
            return None if closes_multiline(remainder, delimiter) else delimiter
        elif line[index] in "\"'":
            quote = line[index]
        elif line[index] == "#":
            return None
        index += 1
    return None

target_marketplace = ("marketplaces", marketplace)
target_plugin = ("plugins", "superpowers@" + marketplace)
marketplace_tables = []
superpowers_plugins = []
source_lines = []
enabled_lines = []
current = None
multiline = None
invalid_header = False
for index, line in enumerate(lines):
    if multiline is not None:
        if closes_multiline(line, multiline):
            multiline = None
        continue
    parsed_header = parse_header(line)
    if parsed_header is not None:
        header, is_array = parsed_header
        current = header
        if not is_array and len(header) == 2 and header[0] == "marketplaces":
            marketplace_tables.append((index, header[1]))
        if not is_array and len(header) == 2 and header[0] == "plugins" and header[1].startswith("superpowers@"):
            superpowers_plugins.append((index, header[1][len("superpowers@"):]))
        continue
    if line.lstrip().startswith("["):
        current = None
        invalid_header = True
        continue
    multiline = starts_multiline(line)
    if multiline is not None:
        continue
    if current == target_marketplace and re.match(r"^\s*source\s*=", line):
        source_lines.append(index)
    if current == target_plugin and re.match(r"""^\s*(?:enabled|"enabled"|'enabled')\s*=""", line):
        enabled_lines.append(index)

def line_ending(line):
    return "\r\n" if line.endswith("\r\n") else "\n"


if mode == "migrate":
    # Rename the single legacy superpowers marketplace identity to the pinned
    # name; refuse ambiguity so a broken config never gets half-rewritten.
    if invalid_header or multiline is not None or len(superpowers_plugins) != 1:
        raise SystemExit(1)
    legacy = superpowers_plugins[0][1]
    legacy_tables = [i for i, name in marketplace_tables if name == legacy]
    target_tables = [i for i, name in marketplace_tables if name == marketplace]
    if legacy == marketplace or len(legacy_tables) != 1 or target_tables:
        raise SystemExit(1)
    if re.match(r"^[A-Za-z0-9_-]+$", marketplace):
        marketplace_key = marketplace
    else:
        marketplace_key = json.dumps(marketplace)
    index = legacy_tables[0]
    lines[index] = "[marketplaces." + marketplace_key + "]" + line_ending(lines[index])
    index = superpowers_plugins[0][0]
    lines[index] = "[plugins." + json.dumps("superpowers@" + marketplace) + "]" + line_ending(lines[index])
    sys.stdout.write("".join(lines))
    raise SystemExit(0)

marketplace_headers = [i for i, name in marketplace_tables if name == marketplace]
plugin_headers = [("plugins", "superpowers@" + name) for _, name in superpowers_plugins]
if invalid_header or multiline is not None or len(marketplace_headers) != 1 or plugin_headers != [target_plugin] or len(source_lines) != 1 or len(enabled_lines) > 1:
    raise SystemExit(1)

if mode == "validate":
    raise SystemExit(0)
if mode != "rewrite" or source is None:
    raise SystemExit(1)
ending = "\r\n" if lines[source_lines[0]].endswith("\r\n") else "\n"
lines[source_lines[0]] = "source = " + json.dumps(source) + ending
if enabled_lines:
    index = enabled_lines[0]
    lines[index] = re.sub(r"(=\s*)true\b", r"\1false", lines[index], count=1)
else:
    lines.insert(superpowers_plugins[0][0] + 1, "enabled = false" + ending)
sys.stdout.write("".join(lines))
PY
}

# Idempotently rewrite source in the uniquely validated marketplace table.
_rewrite_marketplace_source() { # <config> <mkt> <abs>
  local config="$1" mkt="$2" abs="$3" tmp
  tmp="$(mktemp)"
  _superpowers_config_tool rewrite "$config" "$mkt" "$abs" > "$tmp" || { rm -f "$tmp"; return 1; }
  cmp -s "$tmp" "$config" || cat "$tmp" > "$config"
  rm -f "$tmp"
}

_superpowers_config_has_identity() { # <config> <marketplace>
  _superpowers_config_tool validate "$1" "$2"
}

# One-shot legacy-identity migration: rename the single superpowers marketplace
# to the pinned name. The migrated text is installed only after it passes the
# same identity validation, so a refused or partial migration never mutates the
# config.
_migrate_marketplace_identity() { # <config> <marketplace>
  local config="$1" mkt="$2" tmp
  tmp="$(mktemp)"
  if _superpowers_config_tool migrate "$config" "$mkt" > "$tmp" \
    && _superpowers_config_tool validate "$tmp" "$mkt"; then
    cat "$tmp" > "$config"
    rm -f "$tmp"
    return 0
  fi
  rm -f "$tmp"
  return 1
}

# Orchestrate: fix the source path in the committed base config.
ensure_superpowers_wiring() {
  local config="$ICODEX_HOME_DIR/config.toml"
  if [[ ! -f "$config" ]]; then
    log_error "missing $config — cannot configure superpowers"
    return 1
  fi
  local cache mkt marketplace
  cache="$(_superpowers_pinned_cache_dir)" || return 1
  mkt="$(_superpowers_marketplace_name "$cache")"
  _superpowers_config_has_identity "$config" "$mkt" || {
    if _migrate_marketplace_identity "$config" "$mkt"; then
      log_warn "superpowers marketplace identity migrated to $mkt in $config"
    else
      log_error "superpowers marketplace mismatch: expected $mkt in $config"
      return 1
    fi
  }
  marketplace="$(_ensure_superpowers_marketplace_root "$cache" "$mkt")"
  _ensure_superpowers_skill_links "$cache" || return 1
  _rewrite_marketplace_source "$config" "$mkt" "$marketplace"
}

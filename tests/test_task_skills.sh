#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
names=(systematic-debugging test-driven-development verification-before-completion requesting-code-review receiving-code-review
  brainstorming writing-plans executing-plans subagent-driven-development dispatching-parallel-agents)
export HOME="$tmp"
export ICODEX_ROOT="$PWD" ICODEX_SHARED_DIR="$PWD/.codex-isolated" ICODEX_HOME_DIR="$tmp/home"
source lib/core/logging.sh
source lib/plugin/superpowers.sh
skills="$ICODEX_HOME_DIR/skills"
mkdir -p "$skills"
cp "$ICODEX_SHARED_DIR/config.toml" "$ICODEX_HOME_DIR/"
sed -i '/superpowers@superpowers-dev/{n;s/false/true/;}' "$ICODEX_HOME_DIR/config.toml"
old="$ICODEX_SHARED_DIR/plugins/cache/openai-curated/superpowers/11c74d6b/skills"
ln -s "$old/using-superpowers" "$skills/using-superpowers"
ln -s "$old/brainstorming" "$skills/brainstorming"
ln -s "$ICODEX_SHARED_DIR/plugins/cache/other/superpowers/11c74d6b/skills/extra" "$skills/extra"
ln -s "$tmp/custom" "$skills/custom"
echo keep > "$skills/mine"
for pass in 1 2; do
  ensure_superpowers_wiring
  grep -A1 'superpowers@superpowers-dev' "$ICODEX_HOME_DIR/config.toml" | grep -Fx 'enabled = false'
  test ! -L "$skills/using-superpowers"
  test "$(readlink "$skills/custom")" = "$tmp/custom"
  test -L "$skills/extra"
  test "$(cat "$skills/mine")" = keep
done
read_procedure() { python3 "$skills/_shared/superpowers.py" "$1"; }
for name in "${names[@]}"; do
  entry="$skills/$name/SKILL.md"
  grep -qx "name: $name" "$entry"
  grep -q "superpowers.py.*$name" "$entry"
  test "$(grep -lFx "name: $name" "$skills"/*/SKILL.md | wc -l)" -eq 1
  read_procedure "$name" > "$tmp/payload"
  test -s "$tmp/payload"
  if grep -E 'using-superpowers|using-git-worktrees|finishing-a-development-branch|superpowers:' "$tmp/payload"; then exit 1; fi
done
if read_procedure writing-skills 2>/dev/null; then exit 1; fi
for name in using-superpowers using-git-worktrees finishing-a-development-branch writing-skills; do
  test ! -e "$skills/$name"
done
mkdir -p "$tmp/.codex-isolated/skills"
cp -rL "$skills/_shared" "$tmp/.codex-isolated/skills/"
mkdir -p "$tmp/vendor/superpowers"
cp vendor/superpowers/pin "$tmp/vendor/superpowers/"
if python3 "$tmp/.codex-isolated/skills/_shared/superpowers.py" brainstorming 2>/dev/null; then exit 1; fi
for name in brainstorming writing-plans executing-plans subagent-driven-development dispatching-parallel-agents; do
  grep -q 'accepted chain/full' "$skills/$name/SKILL.md"
done
for name in subagent-driven-development dispatching-parallel-agents; do
  grep -q 'explicit user authorization in this session' "$skills/$name/SKILL.md"
done
rm "$skills/brainstorming"
ln -s "$old/writing-plans" "$skills/brainstorming"
if ensure_superpowers_wiring; then exit 1; fi
test "$(readlink "$skills/brainstorming")" = "$old/writing-plans"
rm "$skills/brainstorming"
echo personal > "$skills/brainstorming"
if ensure_superpowers_wiring; then exit 1; fi
test "$(cat "$skills/brainstorming")" = personal

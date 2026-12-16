#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export HOME="$tmp"
H=.codex-isolated
export ICODEX_ROOT="$PWD" ICODEX_SHARED_DIR="$PWD/$H" ICODEX_HOME_DIR="$tmp/home"
mkdir -p "$ICODEX_HOME_DIR"
cp "$H/config.toml" "$ICODEX_HOME_DIR/"
source lib/plugin/superpowers.sh
source lib/plugin/loen.sh
capture() {
  ensure_superpowers_wiring
  ensure_loen_wiring
  grep -A1 '^\[plugins\.' "$ICODEX_HOME_DIR/config.toml"
  ls -1 "$ICODEX_HOME_DIR/skills"
  jq -r '.hooks[][]?.hooks[]?.command' "$H/hooks.json"
}
case ${1:-baseline} in
  baseline)
    test -s "$H/AGENTS.md"
    wc -c "$H/AGENTS.md"
    capture > "$tmp/first"
    capture > "$tmp/second"
    diff -u "$tmp/first" "$tmp/second"
    cat "$tmp/first"
    ;;
  integration)
    export LIB_DIR="$PWD/lib"
    source "$LIB_DIR/launcher/launch.sh"
    mkdir "$tmp/project"
    cat > "$tmp/record" <<'REC'
#!/usr/bin/env bash
set -eu
home="${CLAUDE_CONFIG_DIR:-${CODEX_HOME:-}}"
test -f "$home/hooks/loen-dispatch.py"
for name in loop-start brainstorming systematic-debugging; do
  test -s "$home/skills/$name/SKILL.md"
done
for name in using-superpowers using-git-worktrees finishing-a-development-branch; do
  test ! -e "$home/skills/$name"
done
set -- "$home"/skills/flow-*
test "$#" -eq 7
for name in flow-01-task flow-02-review flow-03-dev flow-04-dev-test flow-05-prod flow-06-prod-test flow-07-done; do
  dir="$home/skills/$name"
  grep -Fxq "name: $name" "$dir/SKILL.md"
  test -s "$dir/../flow-01-task/references/delivery-flow.md"
done
test "$(find -L "$home"/skills/flow-* -name SKILL.md | wc -l)" -eq 7
test "$(find -L "$home"/skills/flow-* -name delivery-flow.md | wc -l)" -eq 1
echo "verified native handoff"
REC
    chmod +x "$tmp/record"
    unset CLAUDE_CONFIG_DIR
    export CODEX_HOME="$ICODEX_HOME_DIR" ICODEX_BIN="$tmp/record"
    cp "$H/hooks.json" "$CODEX_HOME/"
    ln -s "$PWD/$H/hooks" "$CODEX_HOME/hooks"
    for pass in 1 2; do
      capture > "$tmp/$pass"
      grep -F -A1 '[plugins."superpowers@superpowers-dev"]' "$tmp/$pass" | grep -qx 'enabled = false'
      grep -F -A1 '[plugins."loen@ikeniborn"]' "$tmp/$pass" | grep -qx 'enabled = false'
      (cd "$tmp/project"; launch_codex) | grep -Fx 'verified native handoff'
    done
    diff -u "$tmp/1" "$tmp/2"
    export ICODEX_HOME_DIR="$tmp/collision"
    owned="$ICODEX_HOME_DIR/skills/flow-01-task"
    mkdir -p "$owned"
    cp "$H/config.toml" "$ICODEX_HOME_DIR/"
    echo custom > "$owned/SKILL.md"
    log_error() { echo "$*" >&2; }
    if ensure_superpowers_wiring 2>"$tmp/error"; then exit 1; fi
    grep -Fq "skill collision: $owned" "$tmp/error"
    grep -Fxq custom "$owned/SKILL.md"
    ;;
  routing)
    rules="$H/AGENTS.md"
    fix="$H/skills/fix-intent"
    ref="$fix/references/task-modes.md"
    grep -Fq 'Use Flow by default for new development tasks.' "$rules"
    grep -Fq 'Do not start a loop without an explicit request' "$rules"
    grep -Fq 'Do not advance a stage automatically' "$rules"
    grep -Fq 'Reuse the existing task page' "$rules"
    grep -Fq 'Reuse the verified worktree only while its PR/MR remains unmerged.' "$rules"
    grep -Fq 'Resume delivery from the ledger and verified artifact identity.' "$rules"
    if grep -Eq 'superpowers:|using-superpowers|finishing-a-development-branch' "$rules"; then exit 1; fi
    grep -Fq 'references/task-modes.md' "$fix/SKILL.md"
    if grep -F 'superpowers:' "$fix/SKILL.md" "$H/skills/check-chain/SKILL.md"; then exit 1; fi
    grep -Fq 'Recheck the approved body' "$fix/SKILL.md"
    grep -Fq 'Skip design and planning' "$ref"
    grep -Fq 'Require approval after each successful check' "$ref"
    grep -Fq 'check-chain result' "$ref"
    ;;
  finish|skills|loop) bash "tests/test_task_$1.sh" ;;
  *) exit 2 ;;
esac

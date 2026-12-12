#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/helpers.sh"
repo="$(git rev-parse --show-toplevel)"
skills="$repo/.codex-isolated/skills"
workflow="$skills/git-workflow/SKILL.md"
scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=Test GIT_AUTHOR_EMAIL=test@example.org
export GIT_COMMITTER_NAME=Test GIT_COMMITTER_EMAIL=test@example.org
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE
cd "$scratch"
for block in start retire; do
  sed -n "/^<!-- topic-$block -->$/,/^\x60\x60\x60$/p" "$workflow" | sed '1,2d;$d' > "$block.sh"
  test -s "$block.sh" || { echo "Missing workflow block: $block"; exit 1; }
  bash -n "$block.sh"
done
assert_contains "mandatory isolation" "$(cat "$repo/.codex-isolated/AGENTS.md")" 'without asking for confirmation'
assert_contains "closure sweep" "$(cat "$skills/task-ledger/SKILL.md")" 'repository-wide cleanup'
assert_contains "review stays open" "$(cat "$workflow")" 'Keep the branch and worktree while the PR/MR is open'
assert_contains "provider evidence" "$(cat "$workflow")" 'merged source commit'
assert_eq "no in-place checkout" "" "$(grep '^git checkout' "$workflow" || true)"

git init -q --bare -b main origin.git
git init -q -b main "my project"
export root="$PWD/my project" base=main topic=alpha
git -C "$root" remote add origin "$PWD/origin.git"
git -C "$root" commit -qm base --allow-empty
git -C "$root" push -q origin main
echo untouched > "$root/local"
wt="$root-dev-alpha"
bash start.sh
assert_eq "topic branch" dev-alpha "$(git -C "$wt" branch --show-current)"
assert_eq "primary unchanged" main "$(git -C "$root" branch --show-current)"
assert_exit "collision blocks new start" 1 bash start.sh
echo reviewed > "$wt/file"
git -C "$wt" add file
git -C "$wt" commit -qm topic
git -C "$wt" push -q origin dev-alpha
export branch=dev-alpha merged_tip
merged_tip="$(git -C "$wt" rev-parse HEAD)"
assert_exit "open request" 1 env request_state=open side=local bash retire.sh
test -f "$wt/file"

# Simulate a provider squash merge and a concurrent push after the merge check.
git clone -q origin.git provider
git -C provider merge -q --squash origin/dev-alpha
git -C provider commit -qm squash
git -C provider push -q origin main
export request_state=merged
git -C provider push -q origin HEAD:dev-other
git -C provider push -q origin HEAD:dev-new
git -C provider switch -qc concurrent origin/dev-alpha
git -C provider commit -qm concurrent --allow-empty
git -C provider push -q origin HEAD:dev-alpha
assert_exit "concurrent push survives" 1 env side=origin bash retire.sh
assert_eq "remote tip intact" "$(git -C provider rev-parse HEAD)" "$(git --git-dir=origin.git rev-parse dev-alpha)"
echo local > "$wt/untracked"
assert_exit "dirty tree survives" 1 env side=local bash retire.sh
rm "$wt/untracked"
git -C "$root" worktree lock "$wt"
assert_exit "locked tree survives" 128 env side=local bash retire.sh
git -C "$root" worktree unlock "$wt"
side=local bash retire.sh
test ! -e "$wt"
assert_exit "local branch gone" 1 git -C "$root" show-ref --verify --quiet refs/heads/dev-alpha
assert_exit "remote collision prevents reuse" 1 bash start.sh
# Simulate a later merged request for the new tip.
merged_tip="$(git -C provider rev-parse HEAD)"
git -C provider switch -q main
git -C provider merge -q --no-edit concurrent
git -C provider push -q origin main
side=origin bash retire.sh
bash start.sh
assert_eq "reopened from fresh base" "$(git --git-dir=origin.git rev-parse main)" "$(git -C "$wt" rev-parse HEAD)"
merged_tip="$(git --git-dir=origin.git rev-parse dev-other)"
git -C "$root" branch dev-local "$merged_tip"
assert_exit "base protected" 1 env base=dev-other branch=dev-other side=origin bash retire.sh
assert_exit "wrong local tip retained" 1 env branch=dev-local merged_tip="$(git -C "$root" rev-parse HEAD)" side=local bash retire.sh
branch=dev-local side=local bash retire.sh
assert_exit "local-only merged branch gone" 1 git -C "$root" show-ref --verify --quiet refs/heads/dev-local
branch=dev-other side=origin bash retire.sh
assert_exit "remote-only merged branch gone" 1 git --git-dir=origin.git show-ref --verify --quiet refs/heads/dev-other
assert_exit "unrelated branch retained" 0 git --git-dir=origin.git show-ref --verify --quiet refs/heads/dev-new
assert_eq "primary files intact" untouched "$(cat "$root/local")"
finish

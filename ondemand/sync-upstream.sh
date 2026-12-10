#!/usr/bin/env bash
# Merge upstream/master into this fork's master and push it.
#   ondemand/sync-upstream.sh          merge into a sync branch, print the result
#   ondemand/sync-upstream.sh --push   also fast-forward master and push origin
# Merges (never rebases or force-pushes), so master history stays published-safe.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
UP=${UPSTREAM_REMOTE:-upstream}; BR=${UPSTREAM_BRANCH:-master}; PUSH=0
[ "${1:-}" = "--push" ] && PUSH=1

git remote get-url "$UP" >/dev/null 2>&1 || { echo "no '$UP' remote: git remote add $UP <url>" >&2; exit 1; }
[ -z "$(git status --porcelain --untracked-files=no)" ] || { echo "working tree not clean" >&2; exit 1; }
git config rerere.enabled true
git config merge.conflictstyle zdiff3

git fetch "$UP" "$BR"
git fetch origin master
n=$(git rev-list --count "origin/master..$UP/$BR")
[ "$n" -gt 0 ] || { echo "already up to date with $UP/$BR"; exit 0; }
echo "$n new upstream commit(s); files touched that the fork also changed:"
base=$(git merge-base origin/master "$UP/$BR")
comm -12 <(git diff --name-only "$base" origin/master | sort) \
         <(git diff --name-only "$base" "$UP/$BR" | sort) | sed 's/^/  /' || true

# Merge in a throwaway worktree so a conflict never leaves master half-merged.
tmp=$(mktemp -d); trap 'git worktree remove --force "$tmp" 2>/dev/null || true' EXIT
git worktree add -q --detach "$tmp" origin/master
if ! git -C "$tmp" merge --no-edit -m "Merge $UP/$BR into master" "$UP/$BR"; then
  echo; echo "Conflict. Conflicting files:"; git -C "$tmp" diff --name-only --diff-filter=U
  echo "Resolve in a branch: git switch -c sync/upstream origin/master && git merge $UP/$BR"
  git -C "$tmp" merge --abort || true; exit 2
fi
if command -v python3 >/dev/null && [ -f ondemand/service/test_service.py ]; then
  (cd "$tmp/ondemand/service" && python3 -m unittest -q test_service) || { echo "fork tests fail after merge"; exit 3; }
fi
sha=$(git -C "$tmp" rev-parse HEAD)
if [ "$PUSH" = 1 ]; then git push origin "$sha:refs/heads/master"; else
  git branch -f sync/upstream "$sha"; echo "merged OK on branch sync/upstream ($sha); rerun with --push to publish"; fi

# Keeping this fork in sync with upstream

`origin` is the fork (`hereisderek/maidong-ktv-local`), `upstream` is `ffeng1386/maidong-ktv-local`.

## Rules that keep merges conflict-free

1. Fork code lives under `ondemand/` (and `.github/workflows/ondemand-*.yml`). Upstream does not touch those paths.
2. Do not edit upstream files (`app/`, `windows/`, `tools/`, root `AGENTS.md`, `README*`, root `.gitignore`).
   If one must change, keep the edit minimal, in its own commit, and say why in the message.
3. Fork-only ignore rules go in `ondemand/.gitignore`, not the root one.
4. Never rebase or force-push `master`. Sync by merging.
5. Work in PRs from feature branches. Never commit straight to `master`.

## Sync

    ondemand/sync-upstream.sh          # merge into branch sync/upstream, run tests, show overlap
    ondemand/sync-upstream.sh --push   # publish the merge to origin/master

The script merges in a scratch worktree, so a conflict leaves `master` untouched. It enables `rerere`
(git remembers how a conflict was resolved) and `zdiff3` conflict markers.
Exit codes: 0 ok or up to date, 1 setup problem, 2 conflict, 3 fork tests fail.

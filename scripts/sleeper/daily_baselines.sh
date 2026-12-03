#!/usr/bin/env bash
# The daily projection-baseline job. Windows Task Scheduler runs this (task
# "dz-projection-baselines", daily 08:00 ET: before the earliest kickoff, the 9:30 ET
# international games) through wsl.exe with no arguments. It runs
# scripts/sleeper/capture_projection_baselines.py, which saves the current week's raw
# Sleeper + ESPN projections to data/projection_baselines/ (no DB writes). See
# docs/RUNBOOK.md "Projection baselines".
#
# A run missed while the PC was off starts at the next login. That copy may be from after
# some of the week's games; the UTC stamp in each file name says when it was taken.
#
# Runs only on `main`, from the ~/danger-zone-main worktree, like the weekly job: on any
# other branch it logs a refusal and exits 3. A second run while one is going exits 4.
# Log: data/logs/projection_baselines-<UTC date>.log.
set -uo pipefail
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
REPO="$(cd "$(dirname "$(readlink -f "$0")")/../.." && pwd)"
cd "$REPO" || exit 1
mkdir -p data/logs
LOG="data/logs/projection_baselines-$(date -u +%Y%m%d).log"
export PYTHONUNBUFFERED=1
{
  branch="$(git branch --show-current)"
  echo "== $(date -u +%Y-%m-%dT%H:%M:%SZ) projection baselines (branch $branch, $(git rev-parse --short HEAD))"
  if [ "$branch" != "main" ]; then
    echo "== refusing: captures run only on main, not '${branch:-detached HEAD}' (see docs/RUNBOOK.md \"The main copy\")"
    exit 3
  fi
  exec 9>data/logs/projection_baselines.lock
  if ! flock -n 9; then
    echo "== another baseline capture is already running; exiting"
    exit 4
  fi
  uv run python scripts/sleeper/capture_projection_baselines.py 2>&1
  rc=${PIPESTATUS[0]}
  if [ "$rc" -eq 0 ]; then echo "== done: ok"; else echo "== done: FAILED (exit $rc)"; fi
  exit "$rc"
} 2>&1 | tee -a "$LOG"
exit "${PIPESTATUS[0]}"

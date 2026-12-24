#!/usr/bin/env bash
# Nightly alignment (cron, e.g. 00:05). Plans and runs aligner jobs for books in
# progress; see concordance/orchestrate.py for the memory, deadline and CPU guards.
# Example crontab line:
#   5 0 * * * /path/to/concordance/scripts/cron-align.sh
# Arguments are passed to the orchestrator and win over the configured values
# for that run, e.g. a daytime run at default CPU priority that starts nothing
# after 17:00:
#   0 12 * * * /path/to/concordance/scripts/cron-align.sh --cpu-shares 1024 --deadline 17:00
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

# Configuration lives in the git-ignored credential file at the repo root.
if [ -f ./.env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi
STATE="${CONCORDANCE_STATE_DIR:-$HOME/.cache/concordance}"
PYTHON="${CONCORDANCE_PYTHON:-python3}"   # e.g. /path/to/venv/bin/python
mkdir -p "$STATE/runs"

# The orchestrator takes runs/align.lock itself and exits 4 when another run
# holds it, so a run started by hand and a scheduled one can't overlap.
{
  echo "=== $(date -Is) align start"
  "$PYTHON" -m concordance.orchestrate --run "$@"
  rc=$?  # capture first: the $(date) below would reset $?
  if [ "$rc" -eq 4 ]; then
    echo "$(date -Is) align already running"
    rc=0
  else
    echo "=== $(date -Is) align end (exit $rc)"
  fi
} >> "$STATE/runs/align.log" 2>&1
exit "$rc"

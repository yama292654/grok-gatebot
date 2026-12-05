#!/bin/bash
# Start the zero-AI daemon. Refuses unless ZERO_AI_LIVE=1 so we cannot
# accidentally double-run alongside the bots' existing AI polling routines.
set -euo pipefail
ROOT="$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)"
RUNNER="$ROOT/bin/zero_ai_runner.py"
PID_FILE="$ROOT/data/zero_ai.pid"
LOG="$ROOT/logs/zero_ai.daemon.out"
if [ -n "${GATEBOT_PYTHON:-}" ]; then
  PY="$GATEBOT_PYTHON"
elif [ -x "$ROOT/venv/bin/python" ]; then
  PY="$ROOT/venv/bin/python"
else
  PY="python3"
fi
mkdir -p "$ROOT/logs" "$ROOT/data"

if [ "${ZERO_AI_LIVE:-}" != "1" ]; then
  echo "Refusing to start the live zero-AI daemon."
  echo
  echo "If Grok Bot polling routines (scan / trade / risk-check) are still enabled,"
  echo "starting this daemon now would double-run live trading."
  echo
  echo "When those routines are paused, start with:"
  echo "  ZERO_AI_LIVE=1 $0"
  echo
  echo "Safe checks (no live orders, no webhooks):"
  echo "  $PY $RUNNER --dry-test"
  exit 1
fi

if [ -f "$PID_FILE" ]; then
  old=$(cat "$PID_FILE" 2>/dev/null || true)
  if [ -n "${old:-}" ] && kill -0 "$old" 2>/dev/null; then
    # Confirm it is our runner, not a recycled PID.
    if tr '\0' ' ' < "/proc/$old/cmdline" 2>/dev/null | grep -q "zero_ai_runner.py"; then
      echo "Already running (pid $old)."
      exit 0
    fi
  fi
  rm -f "$PID_FILE"
fi

cd "$ROOT"
# Inherit ZERO_AI_LIVE=1 for the daemon's own safety latch.
nohup env ZERO_AI_LIVE=1 "$PY" "$RUNNER" --daemon >>"$LOG" 2>&1 &
disown || true
# Runner writes the pid file; wait briefly for it.
for _ in 1 2 3 4 5; do
  [ -f "$PID_FILE" ] && break
  sleep 0.2
done
echo "Started zero-AI daemon (pid $(cat "$PID_FILE" 2>/dev/null || echo unknown)). logs: $ROOT/logs/zero_ai.log and $LOG"

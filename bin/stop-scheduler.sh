#!/bin/bash
# Stop the zero-AI daemon if it is running. Safe to call when it is not.
set -euo pipefail
ROOT="$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)"
PID_FILE="$ROOT/data/zero_ai.pid"

if [ ! -f "$PID_FILE" ]; then
  echo "No pid file; daemon is not running."
  exit 0
fi
pid=$(cat "$PID_FILE" 2>/dev/null || true)
if [ -z "${pid:-}" ]; then
  rm -f "$PID_FILE"
  echo "Empty pid file removed."
  exit 0
fi
if ! kill -0 "$pid" 2>/dev/null; then
  rm -f "$PID_FILE"
  echo "Stale pid $pid removed; daemon was not running."
  exit 0
fi
if ! tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "zero_ai_runner.py"; then
  echo "Pid $pid is not zero_ai_runner.py; leaving it alone and removing pid file."
  rm -f "$PID_FILE"
  exit 1
fi
kill -TERM "$pid" 2>/dev/null || true
for _ in $(seq 1 15); do
  kill -0 "$pid" 2>/dev/null || break
  sleep 0.2
done
if kill -0 "$pid" 2>/dev/null; then
  echo "Daemon did not exit on SIGTERM; sending SIGKILL."
  kill -KILL "$pid" 2>/dev/null || true
fi
rm -f "$PID_FILE"
echo "Stopped zero-AI daemon (was pid $pid)."

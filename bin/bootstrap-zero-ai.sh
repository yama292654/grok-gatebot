#!/bin/bash
# Re-create runtime dirs after a fresh checkout. Does NOT start the live daemon.
set -euo pipefail
ROOT="$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)"
mkdir -p "$ROOT/logs" "$ROOT/data"
chmod +x "$ROOT/bin/zero_ai_runner.py" "$ROOT/bin/start-scheduler.sh" "$ROOT/bin/stop-scheduler.sh" "$0"
if [ ! -f "$ROOT/data/webhooks.json" ]; then
  echo "No $ROOT/data/webhooks.json yet. Copy $ROOT/webhooks.example.json and fill in webhook URLs before going live."
fi
echo "Bootstrap ok. To run the optional zero-AI daemon:"
echo "  # safe test (no orders, no webhooks):"
if [ -x "$ROOT/venv/bin/python" ]; then
  echo "  $ROOT/venv/bin/python $ROOT/bin/zero_ai_runner.py --dry-test"
else
  echo "  python3 $ROOT/bin/zero_ai_runner.py --dry-test"
fi
echo "  # live (ONLY after AI polling routines are paused):"
echo "  ZERO_AI_LIVE=1 $ROOT/bin/start-scheduler.sh"
echo "  $ROOT/bin/stop-scheduler.sh"

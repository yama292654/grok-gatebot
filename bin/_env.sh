# Sourced by the CLI wrappers. Resolves the repo root from the wrapper path.
ROOT="$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 1
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
if [ -n "${GATEBOT_PYTHON:-}" ]; then
  PY="$GATEBOT_PYTHON"
elif [ -x "$ROOT/venv/bin/python" ]; then
  PY="$ROOT/venv/bin/python"
else
  PY="python3"
fi
mkdir -p "$ROOT/data" "$ROOT/logs"

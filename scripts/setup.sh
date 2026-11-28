#!/bin/sh
# Dev setup: a .venv in the clone with ctxmage installed editable and the test tools. When it exists, the launchers use it. Extra retrieval backends are separate packages:
# install them into the same venv, e.g.  .venv/bin/pip install -e ../my-backend
# and `backend = "auto"` picks the one with the highest priority.
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
. "$ROOT/bin/ctxmage-env.sh"   # finds a Python 3.11+ like the launchers do
[ -n "$PY" ] || { echo "ctxmage: needs Python 3.11+ (set CTXMAGE_PYTHON)"; exit 1; }
_ctx_venv "$ROOT/.venv" || "$PY" -m venv "$ROOT/.venv"
VPY="$ROOT/.venv/bin/python"; [ -x "$VPY" ] || VPY="$ROOT/.venv/Scripts/python.exe"
"$VPY" -m pip install -q --upgrade pip
"$VPY" -m pip install -q -e "$ROOT[dev]"
echo "ctxmage ready: $ROOT/.venv"

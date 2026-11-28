# Sourced by bin/ctxmage and bin/ctxmage-hook. Sets PY, the interpreter to run, and puts the
# plugin's own src/ first on PYTHONPATH, so the code always comes from this plugin folder.
# ctxmage needs only the Python standard library.
#
#   1. The shared venv in $CTXMAGE_HOME, created by install.py.
#      It lives outside the plugin folder, so updates retain installed extensions.
#   2. A dev clone's $ROOT/.venv, when no shared runtime exists.
#   3. Any Python 3.11+ on PATH (CTXMAGE_PYTHON first; `py -3` on Windows).
#   4. None: PY is empty.
#
# On Windows this runs in Git Bash; paths handed to Python are converted to C:/... form.
_ctx_native() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s\n' "$1"; fi; }
_ctx_ok() { "$@" -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1; }
_ctx_venv() {
  for _p in "$1/bin/python" "$1/Scripts/python.exe"; do [ -x "$_p" ] && { PY="$_p"; return 0; }; done
  return 1
}
_ctx_sep=":"; command -v cygpath >/dev/null 2>&1 && _ctx_sep=";"
export PYTHONPATH="$(_ctx_native "$ROOT/src")${PYTHONPATH:+$_ctx_sep$PYTHONPATH}"
export PYTHONUTF8=1
PY=""
if [ -z "$CTXMAGE_HOME" ]; then
  if [ -n "$LOCALAPPDATA" ] && command -v cygpath >/dev/null 2>&1; then
    CTXMAGE_HOME="$(cygpath -u "$LOCALAPPDATA")/ctxmage"
  else
    CTXMAGE_HOME="${XDG_DATA_HOME:-$HOME/.local/share}/ctxmage"
  fi
fi
export PYTHONPYCACHEPREFIX="$(_ctx_native "$CTXMAGE_HOME/pycache")"   # keep bytecode out of the plugin folder
_ctx_venv "$CTXMAGE_HOME/venv" && return 0
_ctx_venv "$ROOT/.venv" && return 0
for _c in "$CTXMAGE_PYTHON" python3.14 python3.13 python3.12 python3.11 python3 python; do
  [ -n "$_c" ] || continue
  _c="$(command -v "$_c" 2>/dev/null)" || continue
  if _ctx_ok "$_c"; then PY="$_c"; return 0; fi
done
if command -v py >/dev/null 2>&1 && _ctx_ok py -3; then   # the Windows launcher
  PY="$(py -3 -c 'import sys; print(sys.executable)')"
  command -v cygpath >/dev/null 2>&1 && PY="$(cygpath -u "$PY")"
fi

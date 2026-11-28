#!/usr/bin/env python3
"""ctxmage without a POSIX shell (PowerShell or cmd on Windows, Codex on Windows):

    python bin/ctxmage.py <command> [args]      the CLI, e.g. `python bin/ctxmage.py setup --agent codex`
    python bin/ctxmage.py hook <Event> [agent]   a hook

Like bin/ctxmage, it runs the code in this folder's src/, in the dev .venv or the shared venv
when one exists, else in the Python that started it."""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def ctxmage_home() -> Path:
    if os.environ.get("CTXMAGE_HOME"):
        return Path(os.environ["CTXMAGE_HOME"])
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "ctxmage"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "ctxmage"


def venv_python(home: Path):
    for v in (home / "venv", ROOT / ".venv"):
        for exe in (v / "Scripts" / "python.exe", v / "bin" / "python"):
            if exe.exists():
                return exe
    return None


def main() -> int:
    args = sys.argv[1:]
    hook = args[:1] == ["hook"]
    module, rest = ("ctxmage.hooks", args[1:]) if hook else ("ctxmage.cli", args)
    home = ctxmage_home()
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT / "src"), os.environ.get("PYTHONPATH")]))
    os.environ["PYTHONUTF8"] = "1"
    os.environ.setdefault("PYTHONPYCACHEPREFIX", str(home / "pycache"))
    exe = venv_python(home)
    if exe is not None and Path(sys.executable).resolve() != exe.resolve():
        return subprocess.call([str(exe), "-m", module, *rest])
    if sys.version_info < (3, 11):
        if hook:
            return 0  # hooks must never break a session
        print("ctxmage needs Python 3.11 or newer.", file=sys.stderr)
        return 1
    sys.path.insert(0, str(ROOT / "src"))
    sys.pycache_prefix = sys.pycache_prefix or os.environ["PYTHONPYCACHEPREFIX"]
    import importlib
    return importlib.import_module(module).main(rest) or 0


if __name__ == "__main__":
    sys.exit(main())

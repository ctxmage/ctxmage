#!/usr/bin/env python3
"""Install ctxmage in an isolated environment and configure the selected agent(s)."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import venv


def install_home() -> Path:
    if os.environ.get("CTXMAGE_HOME"):
        return Path(os.environ["CTXMAGE_HOME"]).expanduser().resolve()
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "ctxmage"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "ctxmage"


def usable(python: Path) -> bool:
    """An interrupted or failed install can leave an environment whose Python or pip does not run."""
    try:
        check = subprocess.run([str(python), "-m", "pip", "--version"], capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return check.returncode == 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", choices=("claude", "codex", "both"), required=True)
    parser.add_argument("--dry-run", action="store_true", help="show the installation steps without changing anything")
    args = parser.parse_args(argv)
    if sys.version_info < (3, 11):
        parser.error("Python 3.11 or newer is required")
    if args.agent in ("claude", "both") and not shutil.which("claude"):
        parser.error("Claude Code CLI is not on PATH; install it before configuring Claude Code")
    if args.agent in ("claude", "both") and os.name == "nt":
        # Claude's plugin command hooks use Git Bash on Windows.
        if not shutil.which("git"):
            parser.error("Claude Code on Windows needs Git for Windows installed")
    root = Path(__file__).resolve().parent
    source = str(root) if (root / "pyproject.toml").exists() and (root / "src/ctxmage").is_dir() else \
        "https://github.com/ctxmage/ctxmage/archive/refs/heads/main.zip"
    target = install_home() / "venv"
    python = target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    commands = [
        [str(python), "-m", "pip", "install", "--upgrade", source],
        [str(python), "-m", "ctxmage.cli", "setup", "--agent", args.agent],
    ]
    print(f"ctxmage: isolated environment: {target}")
    if args.dry_run:
        print(f"Create or reuse a Python environment at {target}")
        for command in commands:
            print(subprocess.list2cmdline(command))
        return 0
    try:
        if not (python.exists() and usable(python)):
            # Symlink the interpreter on POSIX, as `python -m venv` does. A copied interpreter cannot
            # find a shared libpython on macOS (setup-python, mise, pyenv and uv builds).
            venv.EnvBuilder(with_pip=True, symlinks=os.name != "nt", clear=target.exists()).create(target)
        env = os.environ.copy()
        # Package imports and child processes must use the isolated installation.
        for key in ("PYTHONPATH", "PYTHONHOME"):
            env.pop(key, None)
        env["PYTHONUTF8"] = "1"
        for command in commands:
            subprocess.run(command, check=True, env=env, cwd=target)
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"ctxmage: installation did not finish: {error}", file=sys.stderr)
        return 1
    print("ctxmage: installation complete. No PATH or shell-profile changes were made.")
    print("Run other ctxmage commands with:")
    print(subprocess.list2cmdline([str(python), "-m", "ctxmage.cli", "--help"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Install ctxmage in an isolated environment and configure the selected agent(s).

It installs the latest release's wheel (or --version's), checked against the release's
SHA256SUMS, into its own Python environment, then runs `ctxmage setup`, which edits the agent's
configuration. To see those edits first: run with --no-setup, then
`<python> -m ctxmage.cli setup --agent AGENT --dry-run`, then the same without --dry-run."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import venv


def install_home() -> Path:
    if os.environ.get("CTXMAGE_HOME"):
        return Path(os.environ["CTXMAGE_HOME"]).expanduser().resolve()
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "ctxmage"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "ctxmage"


# --- release lookup: copied verbatim into install.py ---
import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

REPO = "ctxmage/ctxmage"
API = f"https://api.github.com/repos/{REPO}"


def _get(url: str, accept: str = "application/vnd.github+json") -> bytes:
    request = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "ctxmage-installer"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def find_release(version: str | None = None) -> dict | None:
    """The release for `version` (v0.3.0 or 0.3.0), or the latest one; None when the repository has
    no release yet. Raises RuntimeError when GitHub can't be asked or `version` doesn't exist."""
    tag = None if not version else (version if version.startswith("v") else "v" + version)
    url = f"{API}/releases/tags/{tag}" if tag else f"{API}/releases/latest"
    try:
        release = json.loads(_get(url))
    except urllib.error.HTTPError as error:
        if error.code == 404 and not tag:
            return None
        raise RuntimeError(f"could not find ctxmage release {tag or 'latest'}: {error}") from error
    except (OSError, ValueError) as error:
        raise RuntimeError(f"could not look up the ctxmage release: {error}") from error
    if not isinstance(release, dict) or not isinstance(release.get("tag_name"), str):
        raise RuntimeError("unexpected release data from GitHub")
    return release


def fetch_source(version: str | None, workdir: Path) -> tuple[str, str]:
    """(what pip installs, a line saying what it is). CTXMAGE_SOURCE wins; then the release's
    wheel, checked against its SHA256SUMS; a release without them gets its tag archive, unchecked;
    no release at all gets main, unchecked."""
    if os.environ.get("CTXMAGE_SOURCE"):
        source = os.environ["CTXMAGE_SOURCE"]
        return source, f"installing from CTXMAGE_SOURCE={source} (not checked)"
    release = find_release(version)
    if release is None:
        return (f"https://github.com/{REPO}/archive/refs/heads/main.zip",
                "no ctxmage release yet: installing main (not checked)")
    tag = release["tag_name"]
    assets = {a.get("name"): a.get("browser_download_url") for a in release.get("assets") or []
              if isinstance(a, dict)}
    wheels = [n for n in assets if isinstance(n, str) and re.fullmatch(r"ctxmage-[^-]+-py3-none-any\.whl", n)]
    if not wheels or "SHA256SUMS" not in assets:
        return (f"https://github.com/{REPO}/archive/refs/tags/{tag}.zip",
                f"release {tag} has no checksummed wheel: installing its source archive (not checked)")
    name = wheels[0]
    try:
        sums = _get(assets["SHA256SUMS"], "application/octet-stream").decode("utf-8")
        data = _get(assets[name], "application/octet-stream")
    except (OSError, UnicodeDecodeError) as error:
        raise RuntimeError(f"could not download ctxmage {tag}: {error}") from error
    expected = next((line.split()[0].lower() for line in sums.splitlines()
                     if line.split()[1:] and line.split()[-1].lstrip("*") == name), None)
    actual = hashlib.sha256(data).hexdigest()
    if expected != actual:
        raise RuntimeError(f"{name} does not match the SHA256SUMS of release {tag}; not installing it")
    workdir.mkdir(parents=True, exist_ok=True)
    wheel = workdir / name
    wheel.write_bytes(data)
    return str(wheel), f"installing ctxmage {tag} ({name}, sha256 {actual[:12]}… matches SHA256SUMS)"
# --- end of release lookup ---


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
    parser.add_argument("--version", help="install this release (e.g. v0.3.0) instead of the latest")
    parser.add_argument("--no-setup", action="store_true",
                        help="install the package only; configure the agent later with `setup` (preview it with --dry-run)")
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
    checkout = (root / "pyproject.toml").exists() and (root / "src/ctxmage").is_dir() and not args.version
    target = install_home() / "venv"
    python = target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    setup = [str(python), "-m", "ctxmage.cli", "setup", "--agent", args.agent]
    print(f"ctxmage: isolated environment: {target}")
    if args.dry_run:
        try:
            release = None if checkout or os.environ.get("CTXMAGE_SOURCE") else find_release(args.version)
        except RuntimeError as error:
            print(f"ctxmage: {error}", file=sys.stderr)
            return 1
        what = (str(root) if checkout else os.environ.get("CTXMAGE_SOURCE")
                or (f"release {release['tag_name']} (its wheel, checked against SHA256SUMS)" if release else "main (no release yet)"))
        print(f"Create or reuse a Python environment at {target}")
        print(f"Install ctxmage from {what} with pip into that environment")
        if not args.no_setup:
            print(subprocess.list2cmdline(setup))
            print("To see the exact edits setup makes, install with --no-setup, then run that command with --dry-run.")
        return 0
    workdir = Path(tempfile.mkdtemp(prefix="ctxmage-install-"))
    try:
        source, note = (str(root), f"installing from {root}") if checkout else fetch_source(args.version, workdir)
    except RuntimeError as error:
        print(f"ctxmage: {error}", file=sys.stderr)
        shutil.rmtree(workdir, ignore_errors=True)
        return 1
    print(f"ctxmage: {note}")
    commands = [[str(python), "-m", "pip", "install", "--upgrade", source]] + ([] if args.no_setup else [setup])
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
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    if args.no_setup:
        print("ctxmage: package installed; no agent configuration was changed. Preview, then configure, with:")
        print(subprocess.list2cmdline(setup + ["--dry-run"]))
        print(subprocess.list2cmdline(setup))
        return 0
    print("ctxmage: installation complete. No PATH or shell-profile changes were made.")
    print("Run other ctxmage commands with:")
    print(subprocess.list2cmdline([str(python), "-m", "ctxmage.cli", "--help"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

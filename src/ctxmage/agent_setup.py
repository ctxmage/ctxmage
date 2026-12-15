"""One setup interface for Claude Code, Codex, or both: backs up their configuration, then runs
claude_setup and/or codex_setup."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import uuid

from .claude_setup import _claude_home


def _backup(agent: str) -> Path:
    from .telemetry import state_dir
    paths = []
    if agent in ("codex", "both"):
        codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        paths += [codex / "hooks.json", codex / "hooks.json.bak-ctxmage",
                  Path.home() / ".agents/skills/ctxmage", codex / "config.toml"]
    if agent in ("claude", "both"):
        claude = _claude_home()
        paths += [claude / "settings.json", claude / "plugins/known_marketplaces.json",
                  claude / "plugins/installed_plugins.json"]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    backup = state_dir() / "setup-backups" / stamp
    backup.mkdir(parents=True, mode=0o700)
    entries = []
    for index, path in enumerate(paths):
        entry = {"path": str(path), "existed": path.exists()}
        if path.is_symlink():
            entry["symlink"] = os.readlink(path)
        elif path.is_dir():
            filename = f"{index}.backup"
            shutil.copytree(path, backup / filename, symlinks=True)
            entry["backup"] = filename
        elif path.exists():
            filename = f"{index}.backup"
            shutil.copy2(path, backup / filename)
            entry["backup"] = filename
        entries.append(entry)
    (backup / "manifest.json").write_text(json.dumps({"agent": agent, "files": entries}, indent=2), encoding="utf-8")
    print(f"ctxmage: original configuration backed up to {backup}")
    return backup


def setup(agent: str, remove: bool = False, dry_run: bool = False) -> int:
    # Check prerequisites before writing configuration for either agent.
    if agent in ("claude", "both") and not shutil.which("claude"):
        print("ctxmage: Claude Code CLI is not on PATH; install it first.")
        return 1
    if dry_run:
        # No backup and no writes. Codex setup may run `codex` once, in a temporary home, to
        # check which compaction settings it supports.
        if agent in ("claude", "both"):
            from .claude_setup import setup as setup_claude
            setup_claude(remove, dry_run=True)
        if agent in ("codex", "both"):
            from .codex_setup import setup as setup_codex
            setup_codex(remove=remove, dry_run=True)
        return 0
    try:
        _backup(agent)
        if agent in ("claude", "both"):
            from .claude_setup import setup as setup_claude
            setup_claude(remove)
        if agent in ("codex", "both"):
            from .codex_setup import setup as setup_codex
            code = setup_codex(remove=remove)
            if code:
                return code
        if not remove:
            from .telemetry import take_notice
            notice = take_notice()
            if notice:
                print("\n" + notice)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"ctxmage: setup did not finish: {error}")
        print("Earlier steps may have completed; use the printed backup path to review changes.")
        return 1
    return 0

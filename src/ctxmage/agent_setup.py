"""One setup interface for Claude Code, Codex, or both."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import uuid


def _claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def _backup(agent: str) -> Path:
    from .telemetry import state_dir
    paths = []
    if agent in ("codex", "both"):
        codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        paths += [codex / "hooks.json", codex / "hooks.json.bak-ctxmage",
                  Path.home() / ".agents/skills/ctxmage"]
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


def _claude(remove: bool) -> None:
    executable = shutil.which("claude")
    if executable is None:
        raise RuntimeError("Claude Code CLI is not on PATH")
    if remove:
        subprocess.run([executable, "plugin", "uninstall", "ctxmage@ctxmage", "--scope", "user"], check=True)
        return
    result = subprocess.run([executable, "plugin", "marketplace", "list", "--json"],
                            check=True, capture_output=True, text=True, encoding="utf-8")
    markets = json.loads(result.stdout)
    if not isinstance(markets, list):
        raise RuntimeError("Unexpected marketplace list from Claude Code; update its CLI")
    if not any(m.get("name") == "ctxmage" for m in markets):
        subprocess.run([executable, "plugin", "marketplace", "add", "ctxmage/ctxmage"], check=True)
    subprocess.run([executable, "plugin", "install", "ctxmage@ctxmage", "--scope", "user"], check=True)
    settings = _claude_home() / "settings.json"
    data = json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else {}
    # Plugin-provided timeouts cannot raise Claude's 1.5s overall exit budget.
    # Allow shell/Python startup and the final local flush, preserving user overrides.
    budget_key = "CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS"
    if budget_key not in os.environ:
        data.setdefault("env", {}).setdefault(budget_key, "5000")
    allow = data.setdefault("permissions", {}).setdefault("allow", [])
    rule = "Bash(ctxmage:*)"
    if rule not in allow:
        allow.append(rule)
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print("ctxmage: Claude Code configured. Restart Claude Code to load the plugin.")


def setup(agent: str, remove: bool = False) -> int:
    # Check prerequisites before writing configuration for either agent.
    if agent in ("claude", "both") and not shutil.which("claude"):
        print("ctxmage: Claude Code CLI is not on PATH; install it first.")
        return 1
    try:
        _backup(agent)
        if agent in ("claude", "both"):
            _claude(remove)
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

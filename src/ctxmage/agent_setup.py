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


PERMISSION_RULE = "Bash(ctxmage:*)"
BUDGET_KEY, BUDGET = "CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS", "5000"


def _unconfigure_claude_settings(settings: Path) -> None:
    """Undo what setup added to settings.json, and nothing else."""
    if not settings.exists():
        return
    data = json.loads(settings.read_text(encoding="utf-8"))
    changed = False
    permissions = data.get("permissions")
    if isinstance(permissions, dict) and PERMISSION_RULE in (permissions.get("allow") or []):
        permissions["allow"] = [rule for rule in permissions["allow"] if rule != PERMISSION_RULE]
        if not permissions["allow"]:
            del permissions["allow"]
        if not permissions:
            del data["permissions"]
        changed = True
    env = data.get("env")
    # Only the value setup writes; a budget the user chose is theirs to keep.
    if isinstance(env, dict) and env.get(BUDGET_KEY) == BUDGET:
        del env[BUDGET_KEY]
        if not env:
            del data["env"]
        changed = True
    if changed:
        settings.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _claude(remove: bool) -> None:
    executable = shutil.which("claude")
    if executable is None:
        raise RuntimeError("Claude Code CLI is not on PATH")
    if remove:
        # Settings first: if the plugin was already uninstalled by hand, the cleanup still happens.
        _unconfigure_claude_settings(_claude_home() / "settings.json")
        subprocess.run([executable, "plugin", "uninstall", "ctxmage@ctxmage", "--scope", "user"], check=True)
        print("ctxmage: Claude Code disconnected. Project maps and the installed package were kept.")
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
    if BUDGET_KEY not in os.environ:
        data.setdefault("env", {}).setdefault(BUDGET_KEY, BUDGET)
    allow = data.setdefault("permissions", {}).setdefault("allow", [])
    if PERMISSION_RULE not in allow:
        allow.append(PERMISSION_RULE)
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

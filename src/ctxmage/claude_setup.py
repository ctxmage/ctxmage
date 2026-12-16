"""Wire ctxmage into Claude Code: the plugin from the ctxmage marketplace, plus user settings.

`ctxmage setup --agent claude` installs the plugin (user scope) and, in ~/.claude/settings.json
(CLAUDE_CONFIG_DIR moves it), allows `Bash(ctxmage:*)`, gives SessionEnd hooks time to flush, and
lowers the auto-compact window unless the user already chose one. `--remove` takes out only what
setup wrote; what setup wrote is recorded in setup.json in the ctxmage state folder.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

from .changes import describe, report
from .settings_io import settings_lock, snapshot, write_json


def _claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


PERMISSION_RULE = "Bash(ctxmage:*)"
BUDGET_KEY, BUDGET = "CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS", "5000"
# Claude Code's auto-compact window, in tokens. The map carries what
# compaction drops, so setup lowers it from Claude Code's default; a choice the user made stays.
WINDOW_KEY = "autoCompactWindow"
WINDOW_ENV = ("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE")
SETUP_STATE = "setup.json"   # what setup wrote, so removal takes out only that


def setup_state() -> dict:
    from .telemetry import state_dir
    try:
        return json.loads((state_dir() / SETUP_STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_setup_state(state: dict) -> None:
    from .telemetry import state_dir
    state_dir().mkdir(parents=True, exist_ok=True)
    path = state_dir() / SETUP_STATE
    write_json(path, state, snapshot(path))


def _user_set_window(data: dict) -> str | None:
    """Where the user already chose an auto-compact window, if anywhere."""
    env = data.get("env") if isinstance(data.get("env"), dict) else {}
    for key in WINDOW_ENV:
        if key in os.environ or key in env:
            return key
    models = data.get("modelSettings") if isinstance(data.get("modelSettings"), dict) else {}
    if any(isinstance(m, dict) and WINDOW_KEY in m for m in models.values()):
        return "modelSettings"
    if WINDOW_KEY in data and data[WINDOW_KEY] != setup_state().get("claude_" + WINDOW_KEY):
        return WINDOW_KEY
    return None


def _set_claude_window(data: dict, dry_run: bool = False, pending: dict | None = None) -> None:
    from .config import install_compact_tokens
    chosen = _user_set_window(data)
    if chosen:
        print(f"ctxmage: auto-compact left as you set it ({chosen}).")
        return
    from .claude_fit import FLOOR, HISTORY, recent_fixed, window_for
    fixed = recent_fixed(_claude_home() / "projects")
    floor = install_compact_tokens()
    window = window_for(fixed, floor)
    data[WINDOW_KEY] = window
    if dry_run:
        return
    state = setup_state()
    state.pop("claude_fixed_tokens", None)
    state.update({"claude_" + WINDOW_KEY: window, FLOOR: floor,
                  HISTORY: {"setup": [time.time(), fixed]} if fixed else {}})
    if pending is not None:
        pending.update(state)
    else:
        save_setup_state(state)
    print(f"ctxmage: Claude Code auto-compact window is {window // 1000}k. Change it with /autocompact.")


def _unconfigure_claude_settings(settings: Path, dry_run: bool = False) -> None:
    """Undo what setup added to settings.json, and nothing else."""
    if not settings.exists():
        return
    raw = snapshot(settings)
    data = json.loads(raw.decode("utf-8-sig"))
    before = copy.deepcopy(data)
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
    state = setup_state()
    ours = state.pop("claude_" + WINDOW_KEY, None)
    if ours is not None:
        if data.get(WINDOW_KEY) == ours:   # still the value setup wrote
            del data[WINDOW_KEY]
            changed = True
    if dry_run:
        report(describe(settings, before, data), f"{settings}: no change")
        return
    if changed:
        write_json(settings, data, raw)
    if ours is not None:
        from .claude_fit import FLOOR, HISTORY
        state.pop(FLOOR, None)
        state.pop(HISTORY, None)
        save_setup_state(state)


def _configured(data: dict, dry_run: bool = False, pending: dict | None = None) -> dict:
    """settings.json with what setup adds; `dry_run` records nothing in setup.json."""
    # Plugin-provided timeouts cannot raise Claude's 1.5s overall exit budget.
    # Allow shell/Python startup and the final local flush, preserving user overrides.
    if BUDGET_KEY not in os.environ:
        data.setdefault("env", {}).setdefault(BUDGET_KEY, BUDGET)
    _set_claude_window(data, dry_run, pending)
    allow = data.setdefault("permissions", {}).setdefault("allow", [])
    if PERMISSION_RULE not in allow:
        allow.append(PERMISSION_RULE)
    return data


def setup(remove: bool = False, dry_run: bool = False) -> None:
    executable = shutil.which("claude")
    if executable is None:
        raise RuntimeError("Claude Code CLI is not on PATH")
    if dry_run:
        print("Claude Code (nothing is changed):")
        if remove:
            print("  run: claude plugin uninstall ctxmage@ctxmage --scope user")
            _unconfigure_claude_settings(_claude_home() / "settings.json", dry_run=True)
            return
        print("  run: claude plugin marketplace add ctxmage/ctxmage   (if not added yet)")
        print("  run: claude plugin install ctxmage@ctxmage --scope user")
        settings = _claude_home() / "settings.json"
        before = json.loads(settings.read_text(encoding="utf-8-sig")) if settings.exists() else {}
        report(describe(settings, before, _configured(copy.deepcopy(before), dry_run=True)),
               f"{settings}: no change")
        return
    if remove:
        # Settings first: if the plugin was already uninstalled by hand, the cleanup still happens.
        with settings_lock():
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
    with settings_lock():
        raw = snapshot(settings)
        pending = {}
        data = _configured(json.loads(raw.decode("utf-8-sig")) if raw is not None else {}, pending=pending)
        write_json(settings, data, raw)
        if pending:
            save_setup_state(pending)
    print("ctxmage: Claude Code configured. Restart Claude Code to load the plugin.")

"""Wire ctxmage into OpenAI Codex (CLI, IDE extension, desktop app) on macOS, Linux or Windows.

`ctxmage setup --agent codex` adds user-level hooks to ~/.codex/hooks.json (CODEX_HOME moves it) and
writes the ctxmage skill to ~/.agents/skills/ctxmage/. It is safe to re-run, and `--remove` takes
both out again. Codex runs new or changed hooks only after you trust them (/hooks in the CLI,
Review hooks in the app).

The hook commands point at whichever copy of ctxmage runs this:
- a clone or a Claude Code plugin install (it has bin/): its launchers. A Claude marketplace
  install sits in a versioned cache folder that changes on every update, so the marketplace's
  own checkout is used instead when it has the launchers;
- a package install (pipx, uv tool, pip): this Python with `-m ctxmage.hooks`.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from importlib import resources
from pathlib import Path

EVENTS = {
    "Stop": {"async": True, "timeout": 120},
    # Codex cancels unfinished background hooks on exit; flush the final turn.
    "SessionEnd": {"timeout": 3},
    "SessionStart": {"matcher": "startup|clear|compact", "timeout": 30, "additionalContextLimit": 12000},
    "UserPromptSubmit": {"timeout": 30, "additionalContextLimit": 12000},
    "PreCompact": {"timeout": 120},
    "PostCompact": {"timeout": 10},
}
OURS = ("ctxmage-hook", "ctxmage.hooks", "ctxmage.py hook", 'ctxmage.py" hook', "ctxmage.py' 'hook'")
WINDOWS = os.name == "nt"


def _source_root() -> Path | None:
    root = Path(__file__).resolve().parents[2]
    return root if (root / "bin" / "ctxmage-hook").exists() else None


def _marketplace_checkout(root: Path) -> Path | None:
    """.../plugins/cache/<marketplace>/<plugin>/<version> -> .../plugins/marketplaces/<marketplace>."""
    parts = root.parts
    for i in range(len(parts) - 3):
        if parts[i] == "plugins" and parts[i + 1] == "cache":
            mkt = Path(*parts[:i + 1]) / "marketplaces" / parts[i + 2]
            return mkt if (mkt / "bin" / "ctxmage-hook").exists() else None
    return None


def plugin_root() -> Path | None:
    """The folder whose launchers the hooks should call, or None for a package install."""
    root = _source_root()
    if root is None:
        return None
    return _marketplace_checkout(root) or root


def _in_versioned_cache(root: Path) -> bool:
    return "/plugins/cache/" in root.as_posix()


def _arg(s: str | Path) -> str:
    """One command-line word. POSIX shells: always quoted. Windows: native path, quoted only when
    it holds a space, because cmd and PowerShell treat a leading quoted word differently."""
    s = str(s)
    if WINDOWS:
        return f'"{s}"' if " " in s else s
    return f'"{s}"'


def _python() -> str:
    return sys.executable or ("python" if WINDOWS else "python3")


def hook_command(event: str, root: Path | None) -> str:
    if WINDOWS:
        args = ([_python(), str(root / "bin" / "ctxmage.py"), "hook", event, "codex"] if root is not None
                else [_python(), "-m", "ctxmage.hooks", event, "codex"])
        # Codex's Windows hook executor fails on a leading quoted executable path.
        # An explicit shell with a PowerShell call operator also handles spaces and
        # apostrophes in Python/plugin paths. -NoProfile keeps user profiles out.
        expression = "& " + " ".join("'" + str(arg).replace("'", "''") + "'" for arg in args)
        return 'powershell.exe -NoProfile -NonInteractive -Command "' + expression + '"'
    if root is not None:
        return f"{_arg((root / 'bin' / 'ctxmage-hook').as_posix())} {event} codex"
    return f"{_arg(_python())} -m ctxmage.hooks {event} codex"


def cli_command() -> str:
    """How a Codex shell runs the CLI: a path on macOS/Linux, a PowerShell call on Windows."""
    root = plugin_root()
    if WINDOWS:
        target = f"{_arg(root / 'bin' / 'ctxmage.py')}" if root else "-m ctxmage.cli"
        return f"& {_arg(_python())} {target}"
    if root is not None:
        return str(root / "bin" / "ctxmage")
    beside = Path(_python()).parent / "ctxmage"   # the script in the same venv (pipx, uv tool)
    if beside.exists():
        return str(beside)
    return f'"{_python()}" -m ctxmage.cli'


def _howto(cmd: str) -> str:
    if not WINDOWS and " " not in cmd:
        return f"\n\n```\nCTX=\"{cmd}\"\n```\n"
    shell = "PowerShell" if WINDOWS else "the shell"
    return (f" In {shell}, wherever this skill writes `$CTX`, write this instead:\n\n```\n{cmd}\n```\n")


def _is_ours(group: dict) -> bool:
    return any(any(o in (h.get("command") or "") for o in OURS) for h in group.get("hooks", []))


def write_hooks(path: Path, root: Path | None, remove: bool = False) -> None:
    h = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak-ctxmage"))
    hooks = h.setdefault("hooks", {})
    for ev in list(hooks):
        kept = [g for g in hooks[ev] if not _is_ours(g)]
        if kept:
            hooks[ev] = kept
        else:
            del hooks[ev]
    if not remove:
        for ev, opts in EVENTS.items():
            opts = dict(opts)
            group = {"matcher": opts.pop("matcher")} if "matcher" in opts else {}
            group["hooks"] = [{"type": "command", "command": hook_command(ev, root), **opts}]
            hooks.setdefault(ev, []).append(group)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(h, indent=2) + "\n", encoding="utf-8")


def write_skill(skills: Path, remove: bool = False) -> Path:
    d = skills / "ctxmage"
    f = d / "SKILL.md"
    if remove:
        f.unlink(missing_ok=True)
        try:
            d.rmdir()
        except OSError:
            pass
        return d
    template = resources.files("ctxmage").joinpath("codex_skill.md").read_text(encoding="utf-8")
    d.mkdir(parents=True, exist_ok=True)
    f.write_text(template.replace("@CTXMAGE_HOWTO@", _howto(cli_command())), encoding="utf-8")
    return d


def setup(remove: bool = False) -> int:
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    hooks_path = codex_home / "hooks.json"
    root = plugin_root()
    write_hooks(hooks_path, root, remove)
    skill = write_skill(Path.home() / ".agents" / "skills", remove)
    if remove:
        print(f"ctxmage: hooks removed from {hooks_path}; skill removed from {skill}")
        return 0
    print(f"ctxmage: hooks written to {hooks_path}")
    print(f"ctxmage: skill written to {skill}")
    print(f"ctxmage: hooks run {hook_command('Stop', root)}")
    if root is not None and _in_versioned_cache(root):
        print("ctxmage: note: that path is a versioned plugin folder and changes when the plugin "
              "updates; run `ctxmage setup --agent codex` again after each update.")
    print("Now trust the hooks once: run codex and type /hooks (or Review hooks in the app).")
    return 0

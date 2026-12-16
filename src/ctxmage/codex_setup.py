"""Wire ctxmage into OpenAI Codex (CLI, IDE extension, desktop app) on macOS, Linux or Windows.

`ctxmage setup --agent codex` adds user-level hooks to ~/.codex/hooks.json (CODEX_HOME moves it),
writes the ctxmage skill to ~/.agents/skills/ctxmage/, and optionally sets a growth limit
on supported Codex versions in ~/.codex/config.toml unless the user already set one. It is safe to
re-run, and `--remove` takes all of it out again. Codex runs new or changed hooks only after
you trust them.

The hook commands point at whichever copy of ctxmage runs this:
- a clone or a Claude Code plugin install (it has bin/): its launchers. A Claude marketplace
  install sits in a versioned cache folder that changes on every update, so the marketplace's
  own checkout is used instead when it has the launchers;
- a package install (pipx, uv tool, pip): this Python with `-m ctxmage.hooks`.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from importlib import resources

from .changes import describe, report
from .settings_io import replace, settings_lock, snapshot, write_json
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


HOOK_REVIEW = ("In the VS Code Codex panel, click the Settings gear, select Hooks, "
               "then click Trust on each ctxmage hook.\n"
               "In the desktop app, open Settings > Hooks. In the Codex CLI, type /hooks.")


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


def write_hooks(path: Path, root: Path | None, remove: bool = False, dry_run: bool = False) -> None:
    raw = snapshot(path)
    h = json.loads(raw.decode("utf-8-sig")) if raw is not None else {}
    before = copy.deepcopy(h)
    if path.exists() and not dry_run:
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
        hooks["SessionStart"].append({"matcher": "startup|resume|clear", "hooks": [
            {"type": "command", "command": hook_command("Recover", root), "async": True, "timeout": 120}]})
    if dry_run:
        report(describe(path, before, h), f"{path}: no change")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, h, raw)


COMPACT_KEY = "model_auto_compact_token_limit"
COMPACT_MARK = "# set by ctxmage setup"
SCOPE_KEY = COMPACT_KEY + "_scope"
# Legacy installs marked only the limit. A different number with that old
# marker may be a manual edit. Record exact values on new installs.
_OUR_COMPACT = re.compile(
    rf'^(?:{COMPACT_KEY}[ \t]*=[ \t]*(?:200000[ \t]+{re.escape(COMPACT_MARK)}'
    rf'|(?P<value>[0-9]+)[ \t]+{re.escape(COMPACT_MARK)} \((?P=value)\))'
    rf'|{SCOPE_KEY}[ \t]*=[ \t]*"body_after_prefix"[ \t]+{re.escape(COMPACT_MARK)})[ \t]*$\n?', re.M)


def supports_body_scope() -> bool:
    """Older clients silently ignore unknown keys. Require positive evidence
    from the offline config parser, without loading the user's configuration."""
    exe = shutil.which("codex")
    if not exe:
        return False
    try:
        with tempfile.TemporaryDirectory() as home:
            result = subprocess.run(
                [exe, "-c", f'{SCOPE_KEY}="probe"', "features", "list"],
                cwd=home, env={**os.environ, "CODEX_HOME": home},
                capture_output=True, timeout=5)
        return (result.returncode != 0 and SCOPE_KEY.encode() in result.stderr
                and b"body_after_prefix" in result.stderr)
    except (OSError, subprocess.TimeoutExpired):
        return False


def read_toml_text(path: Path) -> tuple[str, str, bool]:
    """config.toml as text with "\n" line ends, plus its own line end and whether it had a UTF-8
    BOM (Windows editors add one; tomllib rejects it), so a write can give both back."""
    return _decode_toml(snapshot(path))


def _decode_toml(content):
    raw = (content or b"").decode("utf-8")
    bom = raw.startswith("\ufeff")
    raw = raw.removeprefix("\ufeff")
    nl = "\r\n" if "\r\n" in raw else "\n"
    return raw.replace("\r\n", "\n"), nl, bom


def write_compact_limit(path: Path, remove: bool = False, dry_run: bool = False) -> str:
    """Manage only marked top-level entries. Preserve all other TOML values."""
    if dry_run:
        return _compact_limit(path, remove, True)
    with settings_lock():
        return _compact_limit(path, remove, False)


def _compact_limit(path, remove, dry_run):
    raw = snapshot(path)
    original, nl, bom = _decode_toml(raw)
    text = _OUR_COMPACT.sub("", original)
    try:
        expected = tomllib.loads(original)
        for match in _OUR_COMPACT.finditer(original):
            key = match.group().split("=")[0].strip()
            if key not in expected:
                return "kept"
            del expected[key]
        cfg = tomllib.loads(text)
        # Marker-like lines in strings and nested tables are user content.
        if cfg != expected:
            return "kept"
    except tomllib.TOMLDecodeError:
        return "unreadable"
    # Removing only the scope would silently turn a user-edited growth
    # budget into a total limit. Leave that pair intact even on uninstall.
    if COMPACT_KEY in cfg:
        return "" if remove else "kept"
    # An old managed limit alone does not establish consent. Store explicit
    # preferences separately per Codex home, even when a CLI is temporarily absent.
    from .telemetry import state_dir
    from .config import install_compact_tokens
    key = hashlib.sha256(os.fsencode(path.resolve())).hexdigest()
    pref = state_dir() / f"codex-growth-{key}.json"
    prior = snapshot(pref)
    saved = json.loads(prior) if prior else None
    choice = os.environ.get("CTXMAGE_CODEX_GROWTH_LIMIT")
    if choice not in (None, "0", "1"):
        raise ValueError("CTXMAGE_CODEX_GROWTH_LIMIT must be 0 or 1")
    limit = saved
    if remove or choice == "0":
        limit = None
    elif choice == "1" or saved:
        if not saved or os.environ.get("CTXMAGE_COMPACT_WINDOW"):
            limit = install_compact_tokens(codex=True)
    profiles = cfg.get("profiles")
    overrides = profiles.values() if isinstance(profiles, dict) else ()
    if remove:
        status = "removed" if original != text else ""
    elif SCOPE_KEY in cfg or any(isinstance(p, dict) and (COMPACT_KEY in p or SCOPE_KEY in p)
                                 for p in overrides):
        status = "kept"
    # The CLI cannot establish support in other clients sharing config.toml.
    elif not limit or not supports_body_scope():
        status = "unsupported" if limit else "native"
    else:
        lines = (f"{COMPACT_KEY} = {limit}  {COMPACT_MARK} ({limit})\n"
                 f'{SCOPE_KEY} = "body_after_prefix"  {COMPACT_MARK}\n')
        text = lines + text
        if tomllib.loads(text) != {**cfg, COMPACT_KEY: limit, SCOPE_KEY: "body_after_prefix"}:
            return "kept"
        status = "set"
    if original != text:
        if dry_run:
            changes = [f"{path}: remove {m.group().strip()}" for m in _OUR_COMPACT.finditer(original)]
            changes.extend(f"{path}: add {m.group().strip()}" for m in _OUR_COMPACT.finditer(text))
            report(changes, "")
        else:
            replace(path, (("\ufeff" if bom else "") + text.replace("\n", nl)).encode(), raw)
    if not dry_run and limit != saved and status != "kept":
        if limit is None:
            pref.unlink(missing_ok=True)
        else:
            write_json(pref, limit, prior)
    return status


def write_skill(skills: Path, remove: bool = False, dry_run: bool = False) -> Path:
    d = skills / "ctxmage"
    f = d / "SKILL.md"
    if dry_run:
        if remove and f.exists():
            report([f"{f}: delete"], "")
        elif not remove:
            report([f"{f}: {'rewrite' if f.exists() else 'create'} (ctxmage skill for Codex)"], "")
        return d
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


def setup(remove: bool = False, dry_run: bool = False) -> int:
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    hooks_path = codex_home / "hooks.json"
    root = plugin_root()
    if dry_run:
        print("Codex (nothing is changed):")
        write_hooks(hooks_path, root, remove, dry_run=True)
        write_skill(Path.home() / ".agents" / "skills", remove, dry_run=True)
        status = write_compact_limit(codex_home / "config.toml", remove, dry_run=True)
        if status in ("native", "unsupported"):
            print("  Keep Codex model defaults.")
        if status == "kept":
            report([f"{codex_home / 'config.toml'}: keep your compaction settings"], "")
        return 0
    with settings_lock():
        write_hooks(hooks_path, root, remove)
    skill = write_skill(Path.home() / ".agents" / "skills", remove)
    compact = write_compact_limit(codex_home / "config.toml", remove)
    if remove:
        print(f"ctxmage: hooks removed from {hooks_path}; skill removed from {skill}")
        if compact == "removed":
            print(f"ctxmage: auto-compact limit removed from {codex_home / 'config.toml'}")
        return 0
    print(f"ctxmage: hooks written to {hooks_path}")
    print(f"ctxmage: skill written to {skill}")
    print(f"ctxmage: hooks run {hook_command('Stop', root)}")
    if compact == "set":
        limit = tomllib.loads(read_toml_text(codex_home / "config.toml")[0])[COMPACT_KEY]
        print(f"ctxmage: set Codex's auto-compact threshold to {limit:,} tokens of growth "
              f"({COMPACT_KEY} in config.toml, subject to model caps and config overrides).")
    elif compact == "unsupported":
        print("ctxmage: growth preference saved but CLI support unconfirmed. Using Codex defaults.")
    elif compact == "native":
        print("ctxmage: using Codex model defaults.")
    elif compact == "kept":
        print(f"ctxmage: kept your Codex compaction settings.")
    elif compact == "unreadable":
        print("ctxmage: config.toml did not parse, so the auto-compact limit was not set.")
    if root is not None and _in_versioned_cache(root):
        print("ctxmage: note: that path is a versioned plugin folder and changes when the plugin "
              "updates; run `ctxmage setup --agent codex` again after each update.")
    print("Review and trust the ctxmage hooks.\n" + HOOK_REVIEW)
    return 0

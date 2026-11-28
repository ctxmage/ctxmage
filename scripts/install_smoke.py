#!/usr/bin/env python3
"""Real package install + simulated agent events. No agent login or model calls.

Run from any directory: python scripts/install_smoke.py --agent both
Only the Claude management CLI is a test double; installed hook commands run as-is.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
MARKER = "ctxmage-smoke-cobalt-7391"


def isolated_env(root: Path) -> dict[str, str]:
    # Allow OS/tool discovery and package downloads, but never inherit agent/provider state.
    allowed = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE",
               "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "NUMBER_OF_PROCESSORS",
               "PROCESSOR_ARCHITECTURE", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
               "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    home = root / "user home"
    paths = {
        "HOME": home, "USERPROFILE": home,
        "LOCALAPPDATA": home / "AppData/Local", "APPDATA": home / "AppData/Roaming",
        "XDG_CONFIG_HOME": home / ".config", "XDG_DATA_HOME": home / ".local/share",
        "XDG_CACHE_HOME": home / ".cache", "CODEX_HOME": home / ".codex",
        "CLAUDE_CONFIG_DIR": home / ".claude", "CTXMAGE_HOME": root / "runtime space",
        "CTXMAGE_CONFIG_DIR": home / "ctxmage-config", "CTXMAGE_ENV_FILE": home / "empty-env",
        "TMP": root / "tmp", "TEMP": root / "tmp", "TMPDIR": root / "tmp",
        "PIP_CACHE_DIR": root / "pip-cache", "PYTHONPYCACHEPREFIX": root / "pycache",
    }
    for key, path in paths.items():
        path.mkdir(parents=True, exist_ok=True) if key != "CTXMAGE_ENV_FILE" else None
        env[key] = str(path)
    env.update(CI="1", PYTHONUTF8="1", PYTHONNOUSERSITE="1", PIP_CONFIG_FILE=os.devnull,
               PIP_DISABLE_PIP_VERSION_CHECK="1", CTXMAGE_BUILD_MIN_TOKENS="0")
    return env


def run(command, env, cwd, *, payload=None, timeout=300):
    result = subprocess.run(command if isinstance(command, str) else [str(x) for x in command],
                            shell=isinstance(command, str) and os.name == "nt", cwd=cwd, env=env,
                            input=payload, capture_output=True, text=True,
                            encoding="utf-8", timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"Command failed ({result.returncode}): {command}\n"
                           f"{result.stdout}\n{result.stderr}")
    return result.stdout


def copy_source(source: Path, target: Path):
    shutil.copytree(source, target, ignore=shutil.ignore_patterns(
        ".git", ".venv", ".ctxmage", "__pycache__", ".pytest_cache", "*.egg-info", "build"))


def fake_claude(root: Path, source: Path, env: dict):
    """A management-only double; intentionally cannot run a Claude session."""
    tools = root / "tools"
    tools.mkdir()
    script = tools / "fake_claude.py"
    shutil.copy2(ROOT / "tests/helpers/fake_claude.py", script)
    env["CTXMAGE_SMOKE_SOURCE"] = str(source)
    env["CTXMAGE_SMOKE_CLAUDE_LOG"] = str(root / "claude-commands.jsonl")
    if os.name == "nt":
        wrapper = tools / "claude.cmd"
        wrapper.write_text(f'@echo off\n"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        wrapper = tools / "claude"
        wrapper.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} \"$@\"\n")
        wrapper.chmod(0o755)
    env["PATH"] = str(tools) + os.pathsep + env.get("PATH", "")


def python_in(env):
    return Path(env["CTXMAGE_HOME"]) / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def bash_in(env):
    if os.name == "nt":
        # System32/bash.exe launches WSL, which does not inherit the native hook env.
        git = shutil.which("git", path=env["PATH"])
        if git:
            for parent in Path(git).parents:
                candidate = parent / "bin/bash.exe"
                if candidate.is_file():
                    return str(candidate)
        raise RuntimeError("Claude hook tests require Git for Windows with Git Bash")
    shell = shutil.which("bash", path=env["PATH"])
    if not shell:
        raise RuntimeError("Claude hook tests require bash")
    return shell


def cli(env, project, *args):
    return run([python_in(env), "-m", "ctxmage.cli", "--project", project, *args], env, project)


def hook(env, project, command, payload, *, plugin=None):
    hook_env = dict(env)
    if plugin:
        hook_env["CLAUDE_PLUGIN_ROOT"] = plugin.as_posix()
        shell = bash_in(env)
        args = [shell, "-c", command]
    elif os.name == "nt":
        args = command  # subprocess supplies cmd.exe's required outer quotes.
    else:
        args = ["/bin/sh", "-c", command]
    return run(args, hook_env, project, payload=json.dumps(payload), timeout=60)


def transcript(project: Path, agent: str):
    if agent == "codex":
        path = project / "rollout-smoke.jsonl"
        entries = [
            {"type": "session_meta", "payload": {"id": "smoke-codex", "cwd": str(project)}},
            {"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}},
            {"type": "response_item", "payload": {"type": "message", "id": "u1", "role": "user",
                "content": [{"type": "input_text", "text": f"Remember {MARKER}"}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": f"Recorded {MARKER}"}]}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": 30000, "cached_input_tokens": 20000,
                                      "output_tokens": 50, "total_tokens": 30050},
                "last_token_usage": {"input_tokens": 30000, "cached_input_tokens": 20000,
                                     "output_tokens": 50, "total_tokens": 30050}}}},
        ]
    else:
        path = project / "claude-smoke.jsonl"
        entries = [
            {"type": "user", "uuid": "u1", "message": {"role": "user", "content": f"Remember {MARKER}"}},
            {"type": "assistant", "uuid": "a1", "message": {"id": "m1", "role": "assistant",
                "model": "claude-opus-5-5", "content": [{"type": "text", "text": f"Recorded {MARKER}"}],
                "usage": {"input_tokens": 10000, "cache_read_input_tokens": 20000,
                          "cache_creation_input_tokens": 0, "output_tokens": 50}}},
        ]
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    return path


def check_session(env, project, agent):
    """Validate actual stored session/map/evidence and installed stats; never builds a map."""
    state = project / ".ctxmage"
    session = json.loads((state / "last_session.json").read_text(encoding="utf-8"))
    assert session["agent"] == agent, session
    assert Path(session["transcript_path"]).is_file(), session
    cmap = json.loads((state / "map.json").read_text(encoding="utf-8"))
    assert any(MARKER in n["topic"] + n["details"] for n in cmap["nodes"]), cmap
    assert MARKER in (state / "segments.jsonl").read_text(encoding="utf-8")
    assert not (state / "errors.log").exists(), "hook errors.log exists"
    stats = json.loads(cli(env, project, "stats", "--json"))
    assert stats["calls"] > 0 and stats["input"] > 0 and stats["output"] > 0 and stats["usd"] > 0, stats
    assert MARKER in cli(env, project, "show")
    assert MARKER in cli(env, project, "recall", MARKER)
    assert "model calls" in cli(env, project, "stats")
    return stats


def smoke(root: Path, agent: str):
    env = isolated_env(root)
    source = root / "source checkout"
    copy_source(ROOT, source)
    fake_claude(root, source, env)
    codex_hooks = Path(env["CODEX_HOME"]) / "hooks.json"
    unrelated = {"hooks": [{"type": "command", "command": "echo unrelated"}]}
    codex_hooks.write_text(json.dumps({"hooks": {"Stop": [unrelated]}}))
    settings = Path(env["CLAUDE_CONFIG_DIR"]) / "settings.json"
    settings.write_text(json.dumps({"permissions": {"allow": ["Read(*)"]}, "unrelated": 17}))
    install = [sys.executable, source / "install.py", "--agent", agent]
    print(f"Installing {agent}: {platform.system()} {platform.machine()}", flush=True)
    run(install, env, root)
    location = run([python_in(env), "-c", "import ctxmage; print(ctxmage.__file__)"], env, root).strip()
    # Resolve both: on macOS /var is a symlink to /private/var, and framework builds report the real path.
    assert Path(location).resolve().is_relative_to(Path(env["CTXMAGE_HOME"]).resolve()), location
    agents = ("codex", "claude") if agent == "both" else (agent,)
    snapshots = {}
    for name in agents:
        if name == "codex":
            config = json.loads(codex_hooks.read_text())
            assert config["hooks"]["Stop"][0] == unrelated
            assert (Path(env["HOME"]) / ".agents/skills/ctxmage/SKILL.md").is_file()
            plugin = None
        else:
            plugin = Path(env["CLAUDE_CONFIG_DIR"]) / "plugins/marketplaces/ctxmage"
            config = json.loads((plugin / "hooks/hooks.json").read_text())
            data = json.loads(settings.read_text())
            assert data["unrelated"] == 17 and data["permissions"]["allow"] == ["Read(*)", "Bash(ctxmage:*)"]
        snapshots[name] = config
        project = root / (name + " project \u00e9")
        project.mkdir()
        payload = {"cwd": str(project), "session_id": "smoke-" + name,
                   "transcript_path": str(transcript(project, name))}
        def event(ev):
            groups = config["hooks"][ev]
            command = next(h["command"] for g in groups for h in g["hooks"] if "ctxmage" in h["command"])
            return hook(env, project, command, payload, plugin=plugin)
        event("UserPromptSubmit")
        # Normal threshold skips a short session; zero threshold builds the same session.
        env["CTXMAGE_BUILD_MIN_TOKENS"] = "30000"
        event("Stop")
        assert not (project / ".ctxmage/map.json").exists()
        env["CTXMAGE_BUILD_MIN_TOKENS"] = "0"
        event("Stop")
        stats = check_session(env, project, name)
        assert stats["calls"] == 1 and stats["input"] == 10000 and stats["cache_read"] == 20000, stats
        assert stats["output"] == 50, stats
        before = (project / ".ctxmage/map.json").read_bytes()
        event("Stop")
        assert (project / ".ctxmage/map.json").read_bytes() == before
        event("SessionEnd")
        assert (project / ".ctxmage/map.json").read_bytes() == before
        print(f"PASS {name}: installed hooks -> map/evidence -> show/recall/stats", flush=True)
    run(install, env, root)
    if "codex" in agents:
        assert json.loads(codex_hooks.read_text()) == snapshots["codex"]
    if "claude" in agents:
        assert json.loads(settings.read_text())["permissions"]["allow"].count("Bash(ctxmage:*)") == 1
    cli(env, root, "setup", "--agent", agent, "--remove")
    if "codex" in agents:
        assert json.loads(codex_hooks.read_text()) == {"hooks": {"Stop": [unrelated]}}
        assert not (Path(env["HOME"]) / ".agents/skills/ctxmage/SKILL.md").exists()
    if "claude" in agents:
        # Removal undoes exactly what setup added to settings.json.
        assert json.loads(settings.read_text()) == {"permissions": {"allow": ["Read(*)"]}, "unrelated": 17}
        assert not (Path(env["CLAUDE_CONFIG_DIR"]) / "fake-installed").exists()
    for name in agents:
        assert (root / (name + " project \u00e9") / ".ctxmage/map.json").exists()
    assert not list(Path(env["CTXMAGE_CONFIG_DIR"]).glob("telemetry-sent*"))
    print("PASS reinstall/removal; project maps retained; no usage reports sent", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", choices=("codex", "claude", "both"), default="both")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="ctxmage-install-smoke-") as directory:
        smoke(Path(directory), args.agent)


if __name__ == "__main__":
    main()

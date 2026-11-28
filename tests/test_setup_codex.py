"""`ctxmage setup --agent codex`: hook commands, keeping other hooks, removal, and the launchers."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ctxmage import codex_setup as C

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    return tmp_path


def test_setup_writes_hooks_and_skill_and_keeps_others(home, capsys, monkeypatch):
    monkeypatch.setattr(C, "WINDOWS", False)   # the POSIX command form, on any OS
    hooks = home / ".codex" / "hooks.json"
    hooks.parent.mkdir()
    other = {"hooks": [{"type": "command", "command": "my-linter"}]}
    old = {"hooks": [{"type": "command", "command": '"/another/install/bin/ctxmage-hook" Stop codex'}]}
    hooks.write_text(json.dumps({"hooks": {"Stop": [other, old]}}), encoding="utf-8")
    assert C.setup() == 0
    h = json.loads(hooks.read_text(encoding="utf-8"))["hooks"]
    assert set(h) == set(C.EVENTS)
    assert h["Stop"][0] == other and len(h["Stop"]) == 2            # existing ctxmage entry replaced
    stop = h["Stop"][1]["hooks"][0]
    assert stop["command"] == f'"{ROOT.as_posix()}/bin/ctxmage-hook" Stop codex' and stop["async"] is True
    assert h["SessionStart"][0]["matcher"] == "startup|clear|compact"
    skill = (home / ".agents" / "skills" / "ctxmage" / "SKILL.md").read_text(encoding="utf-8")
    assert f'CTX="{ROOT / "bin" / "ctxmage"}"' in skill and "@CTXMAGE" not in skill
    assert (home / ".codex" / "hooks.json.bak-ctxmage").exists()
    C.setup()                                                       # idempotent
    assert json.loads(hooks.read_text(encoding="utf-8"))["hooks"] == h
    assert C.setup(remove=True) == 0
    assert json.loads(hooks.read_text(encoding="utf-8"))["hooks"] == {"Stop": [other]}
    assert not (home / ".agents" / "skills" / "ctxmage").exists()


def test_windows_commands(monkeypatch):
    monkeypatch.setattr(C, "WINDOWS", True)
    monkeypatch.setattr(C.sys, "executable", r"C:\Python313\python.exe")
    root = Path("/plug")
    assert C.hook_command("Stop", root) == (
        'powershell.exe -NoProfile -NonInteractive -Command "& '
        + rf"'C:\Python313\python.exe' '{root / 'bin' / 'ctxmage.py'}' 'hook' 'Stop' 'codex'" + '"')
    assert C.hook_command("Stop", None) == (
        'powershell.exe -NoProfile -NonInteractive -Command "& '
        + r"'C:\Python313\python.exe' '-m' 'ctxmage.hooks' 'Stop' 'codex'" + '"')
    monkeypatch.setattr(C.sys, "executable", r"C:\Program Files\Python\python.exe")
    assert "& 'C:\\Program Files\\Python\\python.exe' '-m'" in C.hook_command("Stop", None)
    monkeypatch.setattr(C.sys, "executable", r"C:\O'Brien\Python Space\python.exe")
    assert "'C:\\O''Brien\\Python Space\\python.exe'" in C.hook_command("Stop", None)
    assert "PowerShell" in C._howto("& python x.py")


def test_marketplace_checkout_preferred_over_versioned_cache(tmp_path):
    cache = tmp_path / ".claude" / "plugins" / "cache" / "ctxmage" / "ctxmage" / "0.1.0"
    mkt = tmp_path / ".claude" / "plugins" / "marketplaces" / "ctxmage"
    assert C._marketplace_checkout(cache) is None
    (mkt / "bin").mkdir(parents=True)
    (mkt / "bin" / "ctxmage-hook").write_text("", encoding="utf-8")
    assert C._marketplace_checkout(cache) == mkt
    assert C._in_versioned_cache(cache) and not C._in_versioned_cache(mkt)


def test_python_launcher_prefers_shared_runtime_over_development_venv(tmp_path, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("ctxmage_launcher", ROOT / "bin/ctxmage.py")
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    monkeypatch.setattr(launcher, "ROOT", tmp_path / "checkout")
    shared = tmp_path / "runtime/venv/bin/python"
    development = tmp_path / "checkout/.venv/bin/python"
    for path in (shared, development):
        path.parent.mkdir(parents=True)
        path.touch()
    assert launcher.venv_python(tmp_path / "runtime") == shared
    shared.unlink()
    assert launcher.venv_python(tmp_path / "runtime") == development


def test_hook_agent_from_transcript_path(tmp_path, monkeypatch):
    import io
    from ctxmage import engine, hooks
    assert engine.agent_of(r"C:\Users\me\.codex\sessions\2026\x.jsonl") == "codex"
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"cwd": str(tmp_path), "session_id": "S", "transcript_path": "/h/.codex/sessions/rollout-1.jsonl"})))
    hooks.main(["UserPromptSubmit"])
    assert os.environ["CTXMAGE_AGENT"] == "codex"


@pytest.mark.parametrize("launcher", ["sh", "dash", "python"])
def test_launchers_run_the_cli(launcher, tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "CTXMAGE"))}
    env.update(CTXMAGE_HOME=str(tmp_path / "home"), CTXMAGE_PYTHON=sys.executable)
    if launcher == "python":
        cmd = [sys.executable, str(ROOT / "bin" / "ctxmage.py"), "--project", str(tmp_path), "show"]
    else:
        if not shutil.which(launcher):
            pytest.skip(f"no {launcher}")
        cmd = [launcher, str(ROOT / "bin" / "ctxmage"), "--project", str(tmp_path), "show"]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    hook = [sys.executable, str(ROOT / "bin" / "ctxmage.py"), "hook", "UserPromptSubmit"] if launcher == "python" \
        else [launcher, str(ROOT / "bin" / "ctxmage-hook"), "UserPromptSubmit"]
    r = subprocess.run(hook, env=env, input=json.dumps({"cwd": str(tmp_path), "session_id": "S",
                                       "transcript_path": str(tmp_path / "t.jsonl")}),
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and (tmp_path / ".ctxmage" / "last_session.json").exists()
    assert (tmp_path / "home" / "pycache").is_dir()                 # bytecode stays out of the plugin

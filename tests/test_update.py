"""Versioning and `ctxmage update`: one version everywhere, and an update plan for what is installed."""
import json
import os
import subprocess
from urllib.error import HTTPError
from pathlib import Path
from types import SimpleNamespace

import pytest

import ctxmage
from ctxmage import updater

ROOT = Path(__file__).resolve().parents[1]


def test_plugin_and_package_versions_match():
    # Claude Code only sees an update when plugin.json's version changes: bump both together
    plugin = json.loads((ROOT / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    assert plugin["version"] == ctxmage.__version__
    assert 'dynamic = ["version"]' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A venv from install.py, the Claude Code plugin, and Codex hooks from a plugin checkout."""
    home = Path.home()
    py = updater.install_home() / "venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.touch()
    claude = Path(os.environ["CLAUDE_CONFIG_DIR"])
    (claude / "plugins").mkdir(parents=True)
    (claude / "plugins/installed_plugins.json").write_text(json.dumps({"plugins": {"ctxmage@ctxmage": [{}]}}))
    checkout = claude / "plugins/marketplaces/ctxmage"
    (checkout / "src/ctxmage").mkdir(parents=True)
    codex = home / ".codex"
    codex.mkdir(parents=True, exist_ok=True)
    cmd = f'"{checkout.as_posix()}/bin/ctxmage-hook" Stop codex'
    (codex / "hooks.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": cmd}]}]}}))
    monkeypatch.setenv("CTXMAGE_SOURCE", "https://example.invalid/ctxmage.zip")
    monkeypatch.setattr(updater.shutil, "which", lambda name: f"/fake/{name}" if name == "claude" else None)
    return SimpleNamespace(py=py, checkout=checkout)


def test_plan_covers_each_installed_part_in_order(machine):
    steps = updater.plan()
    assert [w for w, *_ in steps] == ["ctxmage package", "Claude Code marketplace", "Claude Code plugin",
                                      "Codex hooks and skill"]
    assert steps[0][1] == [str(machine.py), "-m", "pip", "install", "--upgrade", "https://example.invalid/ctxmage.zip"]
    assert steps[2][1] == ["/fake/claude", "plugin", "update", "ctxmage@ctxmage"]
    what, cmd, env = steps[3]
    assert cmd == [updater.sys.executable, "-m", "ctxmage.cli", "setup", "--agent", "codex"]
    assert env == {"PYTHONPATH": str(machine.checkout / "src")}      # setup reruns from the hooks' own folder


def test_windows_hook_command_gives_the_plugin_folder(tmp_path):
    cmd = ("powershell.exe -NoProfile -NonInteractive -Command \"& 'C:\\Py\\python.exe' "
           "'C:\\Users\\me\\.claude\\plugins\\marketplaces\\ctxmage\\bin\\ctxmage.py' 'hook' 'Stop' 'codex'\"")
    root, python = updater._hook_paths(cmd)
    assert python is None
    assert str(root) == "C:\\Users\\me\\.claude\\plugins\\marketplaces\\ctxmage"


def test_package_install_codex_hooks_rerun_from_the_venv(machine):
    codex = Path.home() / ".codex" / "hooks.json"
    codex.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": f'"{machine.py}" -m ctxmage.hooks Stop codex'}]}]}}))
    assert updater.plan()[-1] == (
        "Codex hooks and skill", [str(machine.py), "-m", "ctxmage.cli", "setup", "--agent", "codex"], {},
    )


def test_external_package_hooks_keep_their_interpreter(machine, monkeypatch, capsys):
    external_python = machine.py.parent / "other environment" / "python"
    codex = Path.home() / ".codex" / "hooks.json"
    codex.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": f'"{external_python}" -m ctxmage.hooks Stop codex'}]}]}}))
    assert "Codex hooks and skill" not in [what for what, *_ in updater.plan()]
    monkeypatch.setattr(updater, "venv_python", lambda: None)
    monkeypatch.setattr(updater, "claude_plugin_installed", lambda: False)
    assert updater.update() == 1
    assert str(external_python) in capsys.readouterr().out


def test_update_runs_steps_and_stops_at_a_failure(machine, monkeypatch, capsys):
    ran = []

    def run(cmd, **kw):
        if kw.get("capture_output"):
            return SimpleNamespace(stdout="0.3.0\n" if ran else "0.2.0\n")
        ran.append(cmd)
        if cmd[1:3] == ["plugin", "update"]:
            raise subprocess.CalledProcessError(1, cmd)
        return SimpleNamespace()

    monkeypatch.setattr(updater.subprocess, "run", run)
    assert updater.update() == 1
    assert len(ran) == 3 and "stopped at Claude Code plugin" in capsys.readouterr().out
    monkeypatch.setattr(updater.subprocess, "run",
                        lambda cmd, **kw: SimpleNamespace(stdout="0.3.0\n") if kw.get("capture_output") else ran.append(cmd))
    assert updater.update() == 0
    out = capsys.readouterr().out
    assert "/reload-plugins" in out and "/hooks" in out


def test_dry_run_and_nothing_installed(machine, monkeypatch, capsys):
    monkeypatch.setattr(updater.subprocess, "run", lambda *a, **k: pytest.fail("dry run ran a command"))
    assert updater.update(dry_run=True) == 0
    assert "PYTHONPATH=" in capsys.readouterr().out
    monkeypatch.setattr(updater, "plan", lambda: [])
    assert updater.update() == 1


def test_release_source_falls_back_only_when_no_release_exists(monkeypatch):
    monkeypatch.delenv("CTXMAGE_SOURCE", raising=False)
    monkeypatch.setattr(updater.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    with pytest.raises(RuntimeError, match="offline"):
        updater.release_source()

    def no_release(*args, **kwargs):
        raise HTTPError("https://api.github.com", 404, "Not Found", None, None)

    monkeypatch.setattr(updater.urllib.request, "urlopen", no_release)
    assert updater.release_source().endswith("/archive/refs/heads/main.zip")

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, *a): return b'{"tag_name": "v0.2.0"}'

    monkeypatch.setattr(updater.urllib.request, "urlopen", lambda *a, **k: Resp())
    assert updater.release_source().endswith("/archive/refs/tags/v0.2.0.zip")


def test_codex_hooks_from_a_dev_clone_are_left_to_git(machine, monkeypatch, capsys):
    clone = machine.checkout.parents[3] / "development"
    (clone / ".git").mkdir(parents=True)
    monkeypatch.setattr(updater, "codex_hook_install", lambda: (True, clone, None))
    assert "Codex hooks and skill" not in [w for w, *_ in updater.plan()]
    updater.update(dry_run=True)
    assert "git pull" in capsys.readouterr().out

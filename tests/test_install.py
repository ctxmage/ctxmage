"""Installer orchestration and agent configuration, using temporary homes and fake CLIs."""
import importlib.util
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ctxmage import agent_setup as setup
from ctxmage import codex_setup
from ctxmage import claude_setup

spec = importlib.util.spec_from_file_location("ctxmage_installer", Path(__file__).parents[1] / "install.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("CTXMAGE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("CTXMAGE_HOME", str(tmp_path / "runtime"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CTXMAGE_TELEMETRY", "0")
    monkeypatch.setattr(setup.shutil, "which", lambda name: f"/fake/{name}")
    return tmp_path


def test_installer_dry_run_never_writes_or_runs_commands(isolated, monkeypatch, capsys):
    monkeypatch.setattr(installer.venv, "EnvBuilder", Mock(side_effect=AssertionError("created environment")))
    monkeypatch.setattr(installer.subprocess, "run", Mock(side_effect=AssertionError("ran command")))
    assert installer.main(["--agent", "codex", "--dry-run"]) == 0
    assert not (isolated / "runtime").exists()
    assert "ctxmage.cli setup --agent codex" in capsys.readouterr().out


def test_installer_uses_isolated_python_and_no_development_extras(isolated, monkeypatch):
    builder = Mock()
    monkeypatch.setattr(installer.venv, "EnvBuilder", lambda **kw: builder)
    calls = []
    monkeypatch.setattr(installer.subprocess, "run", lambda command, **kw: calls.append((command, kw)))
    monkeypatch.setenv("PYTHONPATH", "unrelated-package-directory")
    assert installer.main(["--agent", "codex"]) == 0
    builder.create.assert_called_once_with(isolated / "runtime/venv")
    assert len(calls) == 2
    assert calls[0][0][1:5] == ["-m", "pip", "install", "--upgrade"]
    assert calls[1][0][1:] == ["-m", "ctxmage.cli", "setup", "--agent", "codex"]
    assert "[dev]" not in calls[0][0][-1]
    assert "PYTHONPATH" not in calls[1][1]["env"]


def test_installer_symlinks_interpreter_on_posix(isolated, monkeypatch):
    # A copied interpreter cannot load a shared libpython on macOS; `python -m venv` symlinks too.
    options = {}
    monkeypatch.setattr(installer.venv, "EnvBuilder", lambda **kw: options.update(kw) or Mock())
    monkeypatch.setattr(installer.subprocess, "run", lambda command, **kw: None)
    assert installer.main(["--agent", "codex"]) == 0
    assert options["with_pip"] is True
    assert options["symlinks"] is (installer.os.name != "nt")
    assert options["clear"] is False


def _existing_python(isolated):
    python = isolated / "runtime/venv" / ("Scripts/python.exe" if installer.os.name == "nt" else "bin/python")
    python.parent.mkdir(parents=True)
    python.write_text("")
    return python


@pytest.mark.parametrize("works, rebuilt", [(True, False), (False, True)])
def test_installer_reuses_working_environment_and_rebuilds_broken_one(isolated, monkeypatch, works, rebuilt):
    python = _existing_python(isolated)
    options = []
    monkeypatch.setattr(installer.venv, "EnvBuilder", lambda **kw: options.append(kw) or Mock())
    calls = []
    def run(command, **kw):
        calls.append(command)
        if command[1:] == ["-m", "pip", "--version"]:
            return SimpleNamespace(returncode=0 if works else 1)
    monkeypatch.setattr(installer.subprocess, "run", run)
    assert installer.main(["--agent", "codex"]) == 0
    assert calls[0] == [str(python), "-m", "pip", "--version"]
    assert [o["clear"] for o in options] == ([True] if rebuilt else [])
    assert calls[1][1:5] == ["-m", "pip", "install", "--upgrade"]


def test_missing_claude_fails_before_any_installation(isolated, monkeypatch):
    monkeypatch.setattr(installer.shutil, "which", lambda name: None)
    with pytest.raises(SystemExit):
        installer.main(["--agent", "both"])
    assert not (isolated / "runtime").exists()


def test_install_failure_does_not_configure_agents(isolated, monkeypatch):
    monkeypatch.setattr(installer.venv, "EnvBuilder", lambda **kw: Mock())
    run = Mock(side_effect=subprocess.CalledProcessError(1, ["pip"]))
    monkeypatch.setattr(installer.subprocess, "run", run)
    assert installer.main(["--agent", "codex"]) == 1
    assert run.call_count == 1


def test_codex_setup_snapshots_original_config_and_absence(isolated):
    hooks = isolated / "codex/hooks.json"
    hooks.parent.mkdir()
    original = '{"hooks":{"Stop":[{"hooks":[{"command":"my-linter"}]}]}}\n'
    hooks.write_text(original, encoding="utf-8")
    assert setup.setup("codex") == 0
    assert setup.setup("codex") == 0
    manifests = sorted((isolated / "config/setup-backups").glob("*/manifest.json"))
    assert len(manifests) == 2
    # Find the snapshot taken before the first installation, irrespective of UUID order.
    records = [(path, json.loads(path.read_text())) for path in manifests]
    first_path, first = next((path, data) for path, data in records if not data["files"][1]["existed"])
    assert (first_path.parent / first["files"][0]["backup"]).read_text() == original
    assert first["files"][2]["existed"] is False
    active = json.loads(hooks.read_text())["hooks"]
    assert len(active["Stop"]) == 2
    assert active["Stop"][0]["hooks"][0]["command"] == "my-linter"


def test_claude_setup_preserves_permissions_and_skips_registered_marketplace(isolated, monkeypatch):
    settings = isolated / "claude/settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"permissions": {"allow": ["Read(*)"]}, "other": True}))
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(stdout='[{"name":"ctxmage"}]')
    monkeypatch.setattr(setup.subprocess, "run", run)
    assert setup.setup("claude") == 0
    assert setup.setup("claude") == 0
    result = json.loads(settings.read_text())
    assert result["permissions"]["allow"] == ["Read(*)", "Bash(ctxmage:*)"]
    assert result["other"] is True
    assert result["env"]["CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS"] == "5000"
    assert not any("add" in command for command in calls)
    assert any(command[1:4] == ["plugin", "install", "ctxmage@ctxmage"] for command in calls)


def test_claude_preserves_explicit_exit_budget(isolated, monkeypatch):
    settings = isolated / "claude/settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"env": {"CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS": "9000"}}))
    monkeypatch.setattr(setup.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout='[{"name":"ctxmage"}]'))
    assert setup.setup("claude") == 0
    assert json.loads(settings.read_text())["env"]["CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS"] == "9000"


def test_claude_remove_undoes_only_what_setup_added(isolated, monkeypatch):
    settings = isolated / "claude/settings.json"
    settings.parent.mkdir()
    original = {"permissions": {"allow": ["Read(*)"]}, "other": True}
    settings.write_text(json.dumps(original))
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(stdout='[{"name":"ctxmage"}]')
    monkeypatch.setattr(setup.subprocess, "run", run)
    monkeypatch.delenv("CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS", raising=False)
    assert setup.setup("claude") == 0
    assert setup.setup("claude", remove=True) == 0
    assert json.loads(settings.read_text()) == original
    assert any(command[1:4] == ["plugin", "uninstall", "ctxmage@ctxmage"] for command in calls)


def test_claude_remove_drops_emptied_sections_and_keeps_user_budget(isolated, monkeypatch):
    settings = isolated / "claude/settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"permissions": {"allow": ["Bash(ctxmage:*)"]},
                                    "env": {"CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS": "9000"}}))
    monkeypatch.setattr(setup.subprocess, "run", lambda *args, **kw: SimpleNamespace(stdout="[]"))
    assert setup.setup("claude", remove=True) == 0
    assert json.loads(settings.read_text()) == {"env": {"CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS": "9000"}}


def test_both_runs_each_agent_and_remove_keeps_maps(isolated, monkeypatch):
    claude = Mock()
    codex = Mock(return_value=0)
    monkeypatch.setattr(claude_setup, "setup", claude)
    monkeypatch.setattr(codex_setup, "setup", codex)
    assert setup.setup("both", remove=True) == 0
    claude.assert_called_once_with(True)
    codex.assert_called_once_with(remove=True)


def test_invalid_claude_marketplace_output_returns_failure_with_backup(isolated, monkeypatch):
    monkeypatch.setattr(setup.subprocess, "run", lambda *args, **kw: SimpleNamespace(stdout="{}"))
    assert setup.setup("claude") == 1
    assert list((isolated / "config/setup-backups").glob("*/manifest.json"))


def test_setup_cli_dispatches_without_opening_project_store(monkeypatch):
    from ctxmage import cli
    configured = Mock(return_value=0)
    monkeypatch.setattr(setup, "setup", configured)
    monkeypatch.setattr(cli.engine, "open_store", Mock(side_effect=AssertionError("opened map")))
    assert cli.main(["setup", "--agent", "codex"]) == 0
    configured.assert_called_once_with("codex", remove=False, dry_run=False)


@pytest.fixture
def public_defaults(monkeypatch):
    monkeypatch.setenv("CTXMAGE_CODEX_GROWTH_LIMIT", "1")
    monkeypatch.setattr(codex_setup, "supports_body_scope", lambda: True)
    from ctxmage import config
    monkeypatch.setattr(config, "addon_defaults", lambda: {})   # no add-on, whatever is installed
    monkeypatch.delenv("CTXMAGE_COMPACT_WINDOW", raising=False)
    for key in claude_setup.WINDOW_ENV:
        monkeypatch.delenv(key, raising=False)


def test_claude_setup_lowers_auto_compact_and_remove_takes_only_its_value(isolated, monkeypatch, public_defaults):
    settings = isolated / "claude/settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"other": True}))
    monkeypatch.setattr(setup.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout='[{"name":"ctxmage"}]'))
    monkeypatch.delenv("CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS", raising=False)
    assert setup.setup("claude") == 0
    assert json.loads(settings.read_text())["autoCompactWindow"] == 200_000
    assert setup.setup("claude") == 0                          # a re-run treats its own value as its own
    assert json.loads(settings.read_text())["autoCompactWindow"] == 200_000
    assert setup.setup("claude", remove=True) == 0
    assert json.loads(settings.read_text()) == {"other": True}


@pytest.mark.parametrize("user", [{"autoCompactWindow": 500_000},
                                  {"modelSettings": {"claude-opus-5-5": {"autoCompactWindow": "auto"}}},
                                  {"env": {"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "50"}}])
def test_claude_setup_keeps_the_users_auto_compact_choice(isolated, monkeypatch, public_defaults, user):
    settings = isolated / "claude/settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps(user))
    monkeypatch.setattr(setup.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout='[{"name":"ctxmage"}]'))
    assert setup.setup("claude") == 0
    result = json.loads(settings.read_text())
    assert result.get("autoCompactWindow") == user.get("autoCompactWindow")
    assert setup.setup("claude", remove=True) == 0
    assert json.loads(settings.read_text()).get("autoCompactWindow") == user.get("autoCompactWindow")


def test_compact_point_follows_add_on_default_with_a_floor(monkeypatch):
    from ctxmage import config
    monkeypatch.delenv("CTXMAGE_COMPACT_WINDOW", raising=False)
    monkeypatch.setattr(config, "addon_defaults", lambda: {"compact_window": 60_000, "nudge_threshold": 999})
    assert config.install_compact_tokens() == 100_000
    monkeypatch.setattr(config, "addon_defaults", lambda: {"compact_window": 150_000})
    assert config.install_compact_tokens() == 150_000


def test_codex_compact_limit_goes_before_tables_and_respects_the_user(tmp_path, public_defaults):
    cfg = tmp_path / "config.toml"
    cfg.write_text('model = "gpt-5.6"\n\n[profiles.fast]\nmodel = "gpt-5.6-luna"\n')
    assert codex_setup.write_compact_limit(cfg) == "set"
    import tomllib
    data = tomllib.loads(cfg.read_text())
    assert data["model_auto_compact_token_limit"] == 130_000 and "model_auto_compact_token_limit" not in data["profiles"]["fast"]
    assert codex_setup.write_compact_limit(cfg) == "set"           # idempotent: one line, not two
    assert cfg.read_text().count("model_auto_compact_token_limit =") == 1
    assert codex_setup.write_compact_limit(cfg, remove=True) == "removed"
    assert cfg.read_text() == 'model = "gpt-5.6"\n\n[profiles.fast]\nmodel = "gpt-5.6-luna"\n'
    cfg.write_text("model_auto_compact_token_limit = 300000\n")
    assert codex_setup.write_compact_limit(cfg) == "kept"
    assert codex_setup.write_compact_limit(cfg, remove=True) == ""
    assert cfg.read_text() == "model_auto_compact_token_limit = 300000\n"
    missing = tmp_path / "new" / "config.toml"
    assert codex_setup.write_compact_limit(missing) == "set"
    assert tomllib.loads(missing.read_text())["model_auto_compact_token_limit"] == 130_000


def test_codex_compact_limit_keeps_windows_line_ends_and_bom(tmp_path, public_defaults):
    cfg = tmp_path / "config.toml"
    original = '\ufeffmodel = "gpt-5.6"\r\n\r\n[profiles.fast]\r\nmodel = "gpt-5.6-luna"\r\n'.encode("utf-8")
    cfg.write_bytes(original)
    assert codex_setup.write_compact_limit(cfg) == "set"
    raw = cfg.read_bytes()
    assert raw.startswith("\ufeff".encode("utf-8")) and b"\n" not in raw.replace(b"\r\n", b"")
    assert b"model_auto_compact_token_limit = 130000" in raw
    from ctxmage import compact_point
    assert compact_point.codex_trigger("gpt-5.6-sol", tmp_path) == int(272_000 * 0.9)   # setup's line ignored
    assert codex_setup.write_compact_limit(cfg, remove=True) == "removed"
    assert cfg.read_bytes() == original


def test_claude_setup_reads_settings_saved_with_a_bom(isolated, monkeypatch, public_defaults):
    settings = isolated / "claude/settings.json"
    settings.parent.mkdir()
    settings.write_bytes("\ufeff".encode("utf-8") + json.dumps({"other": True}).encode("utf-8"))
    monkeypatch.setattr(setup.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout='[{"name":"ctxmage"}]'))
    assert setup.setup("claude") == 0
    assert json.loads(settings.read_text(encoding="utf-8"))["other"] is True


def test_installer_no_setup_installs_the_package_only(isolated, monkeypatch, capsys):
    ran = []
    monkeypatch.setattr(installer.venv, "EnvBuilder", lambda **kw: Mock())
    monkeypatch.setattr(installer.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    assert installer.main(["--agent", "codex", "--no-setup"]) == 0
    assert len(ran) == 1 and ran[0][1:5] == ["-m", "pip", "install", "--upgrade"]
    out = capsys.readouterr().out
    assert "no agent configuration was changed" in out and "setup --agent codex --dry-run" in out


def test_setup_dry_run_lists_changes_and_changes_nothing(isolated, monkeypatch, capsys, public_defaults):
    settings = isolated / "claude/settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"other": True}))
    hooks = isolated / "codex/hooks.json"
    hooks.parent.mkdir()
    hooks.write_text('{"hooks": {}}')
    monkeypatch.setattr(setup.subprocess, "run", Mock(side_effect=AssertionError("ran a command")))
    monkeypatch.delenv("CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS", raising=False)
    files = lambda: sorted(p.relative_to(isolated).as_posix() for p in isolated.rglob("*") if p.is_file())
    before = files()
    assert setup.setup("both", dry_run=True) == 0
    assert files() == before                                    # no backup, no skill, no setup.json
    assert json.loads(settings.read_text()) == {"other": True}
    out = capsys.readouterr().out
    assert "set autoCompactWindow = 200000" in out
    assert 'add to permissions.allow: "Bash(ctxmage:*)"' in out
    assert "set env.CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS" in out and "plugin install ctxmage@ctxmage" in out
    assert "add to hooks.Stop" in out and "SKILL.md: create" in out
    assert "model_auto_compact_token_limit = 130000" in out


"""Check the acceptance runner's isolation and failure criteria without model calls."""
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import time

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
spec = importlib.util.spec_from_file_location("install_smoke", SCRIPTS / "install_smoke.py")
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)


def test_child_environment_never_inherits_personal_agent_state(tmp_path, monkeypatch):
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AWS_PROFILE", "CODEX_HOME",
                 "CLAUDE_CONFIG_DIR", "CTXMAGE_HOME", "CTXMAGE_ENV_FILE", "PYTHONPATH",
                 "CTXMAGE_TEST_OPENAI_API_KEY"):
        monkeypatch.setenv(name, "personal-state-must-not-leak")
    env = smoke.isolated_env(tmp_path)
    assert "personal-state-must-not-leak" not in env.values()
    for name in ("HOME", "USERPROFILE", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "CTXMAGE_HOME",
                 "CTXMAGE_CONFIG_DIR", "CTXMAGE_ENV_FILE", "TEMP", "PIP_CACHE_DIR"):
        assert Path(env[name]).is_relative_to(tmp_path)
    assert env["CI"] == "1" and env["PYTHONNOUSERSITE"] == "1"
    assert "CTXMAGE_TELEMETRY" not in env  # production default is not changed
    assert "OPENAI_API_KEY" not in env and "ANTHROPIC_API_KEY" not in env


def test_session_check_rejects_missing_hooks_and_empty_maps(tmp_path):
    with pytest.raises(FileNotFoundError):
        smoke.check_session({}, tmp_path, "codex")
    state = tmp_path / ".ctxmage"
    state.mkdir()
    transcript = tmp_path / "rollout.jsonl"
    transcript.touch()
    (state / "last_session.json").write_text(json.dumps(
        {"agent": "codex", "transcript_path": str(transcript)}))
    (state / "map.json").write_text('{"nodes":[]}')
    with pytest.raises(AssertionError):
        smoke.check_session({}, tmp_path, "codex")


def test_session_check_requires_usage_and_no_hook_errors(tmp_path, monkeypatch):
    state = tmp_path / ".ctxmage"
    state.mkdir()
    transcript = tmp_path / "rollout.jsonl"
    transcript.touch()
    (state / "last_session.json").write_text(json.dumps(
        {"agent": "codex", "transcript_path": str(transcript)}))
    (state / "map.json").write_text(json.dumps({"nodes": [{"topic": smoke.MARKER, "details": ""}]}))
    (state / "segments.jsonl").write_text(smoke.MARKER)
    monkeypatch.setattr(smoke, "cli", lambda *args: json.dumps(
        {"calls": 0, "input": 0, "output": 0, "usd": 0}))
    with pytest.raises(AssertionError):
        smoke.check_session({}, tmp_path, "codex")
    (state / "errors.log").write_text("hook failed")
    with pytest.raises(AssertionError, match="hook errors"):
        smoke.check_session({}, tmp_path, "codex")


def test_live_requires_explicit_disposable_machine(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import live_acceptance
    monkeypatch.setattr(sys, "argv", ["live_acceptance.py", "--agent", "codex"])
    with pytest.raises(SystemExit) as exc:
        live_acceptance.main()
    assert exc.value.code == 2


def test_live_requires_dedicated_credential_before_install(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import live_acceptance
    monkeypatch.delenv("CTXMAGE_TEST_OPENAI_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="Missing CTXMAGE_TEST_OPENAI_API_KEY"):
        live_acceptance.acceptance(tmp_path, "codex")
    assert not list(tmp_path.iterdir())


def test_live_cli_path_does_not_require_path_registration(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import live_acceptance
    executable = tmp_path / "editor extension" / "codex.exe"
    executable.parent.mkdir()
    executable.touch()
    calls = []
    def which(name, *, path):
        calls.append((name, path))
        return str(executable) if name == str(executable) else None
    monkeypatch.setattr(live_acceptance.shutil, "which", which)
    env = {"PATH": "original-path"}
    assert live_acceptance.resolve_agent("codex", env, str(executable)) == str(executable.resolve())
    assert calls == [(str(executable), "original-path")]
    assert env["PATH"].startswith(str(executable.parent))
    assert env["PATH"].endswith("original-path")


def test_live_missing_cli_explains_path_override(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import live_acceptance
    monkeypatch.setattr(live_acceptance.shutil, "which", lambda *args, **kw: None)
    with pytest.raises(RuntimeError, match="--agent-cli"):
        live_acceptance.resolve_agent("codex", {"PATH": ""})


@pytest.mark.parametrize("agent,version", [("claude", "codex-cli 0.162.0-alpha.17.2"),
                                           ("codex", "2.1.330 (Claude Code)")])
def test_live_rejects_wrong_agent_executable(agent, version, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import live_acceptance as live
    with pytest.raises(RuntimeError, match="executable identifies itself"):
        live.validate_agent_version(agent, version)


@pytest.mark.parametrize("agent,version", [("codex", "codex-cli 0.162.0-alpha.17.2"),
                                           ("claude", "2.1.330 (Claude Code)")])
def test_live_accepts_matching_agent_executable(agent, version, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import live_acceptance as live
    live.validate_agent_version(agent, version)


def test_live_progress_and_successful_stderr_are_kept(tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import live_acceptance as live
    def process(*args, **kwargs):
        time.sleep(0.03)
        return SimpleNamespace(returncode=0, stdout="marker", stderr="hook Failed; test-secret")
    monkeypatch.setattr(live.subprocess, "run", process)
    logs = {}
    assert live.run_step(["agent"], {}, tmp_path, label="Session", logs=logs,
                         secret="test-secret", heartbeat=0.005) == "marker"
    output = capsys.readouterr().out
    assert "[start] Session" in output and "[running] Session" in output and "[done] Session" in output
    assert "hook Failed" in logs["Session"] and "test-secret" not in logs["Session"]


def test_diagnostics_keep_hook_errors_without_auth_or_transcripts(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import live_acceptance as live
    root = tmp_path / "run"
    state = root / "live project \u00e9/.ctxmage"
    state.mkdir(parents=True)
    (state / "errors.log").write_text("failed: test-secret")
    (state / "segments.jsonl").write_text("RAW TRANSCRIPT")
    auth = root / "user home/.codex/auth.json"
    auth.parent.mkdir(parents=True)
    auth.write_text("PRIVATE LOGIN")
    destination = tmp_path / "diagnostics"
    destination.mkdir()
    monkeypatch.setattr(live.tempfile, "mkdtemp", lambda **kwargs: str(destination))
    live.save_diagnostics(root, {"agent stderr": "hook Failed; test-secret"}, "test-secret")
    text = (destination / "diagnostics.json").read_text(encoding="utf-8")
    assert "[REDACTED]" in text and "test-secret" not in text
    assert "PRIVATE LOGIN" not in text and "RAW TRANSCRIPT" not in text
    assert "hook Failed" in text and "errors.log" in text

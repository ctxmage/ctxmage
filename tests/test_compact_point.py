"""Where the agent would auto-compact without ctxmage, read from the user's own setup."""
import json

import pytest

from ctxmage import compact_point as cp


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def claude(tmp_path):
    return tmp_path / "claude-home"


def trig(model, claude, project=None, env=None, ours=None):
    return cp.claude_trigger(model, project, home=claude, env=env or {}, ours=ours)


def test_defaults_by_model(claude):
    assert trig("claude-opus-5-5", claude) == 367_000            # 400k auto window, ~33k margin
    assert trig("claude-sonnet-5-5", claude) == 367_000
    assert trig("claude-sonnet-4-6", claude) == 167_000          # 200k model
    assert trig("claude-opus-4-6[1m]", claude) == 367_000
    assert trig("us.anthropic.claude-opus-5-5-v1:0", claude) == 367_000
    assert trig("claude-opus-4-20250514", claude) == 167_000     # a date is not a minor version
    assert trig("claude-opus-5-5", claude, env={"CLAUDE_CODE_DISABLE_1M_CONTEXT": "1"}) == 167_000


def test_user_settings_per_model_then_top_level(claude):
    _write(claude / "settings.json", {"autoCompactWindow": 300_000,
                                      "modelSettings": {"claude-opus-5-5": {"autoCompactWindow": "1M"}}})
    assert trig("claude-opus-5-5", claude) == 967_000
    assert trig("claude-sonnet-5-5", claude) == 267_000
    _write(claude / "settings.json", {"autoCompactWindow": 300_000,
                                      "modelSettings": {"claude-opus-5-5": {"autoCompactWindow": "auto"}}})
    assert trig("claude-opus-5-5", claude) == 367_000            # "auto" = the default, not the top level


def test_setups_own_value_is_not_the_baseline(claude):
    _write(claude / "settings.json", {"autoCompactWindow": 200_000})
    assert trig("claude-opus-5-5", claude, ours=200_000) == 367_000
    assert trig("claude-opus-5-5", claude, ours=150_000) == 167_000   # the user changed it since: theirs


def test_project_settings_and_env_win(claude, tmp_path):
    project = tmp_path / "proj"
    _write(claude / "settings.json", {"autoCompactWindow": 300_000})
    _write(project / ".claude/settings.json", {"autoCompactWindow": 250_000})
    assert trig("claude-opus-5-5", claude, project) == 217_000
    _write(project / ".claude/settings.local.json", {"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "500k"}})
    assert trig("claude-opus-5-5", claude, project) == 467_000
    assert trig("claude-opus-5-5", claude, project, env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "150000"}) == 117_000


def test_window_limits_and_percent_override(claude):
    assert trig("claude-opus-5-5", claude, env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "50000"}) == 67_000   # 100k floor
    assert trig("claude-sonnet-4-6", claude, env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "1M"}) == 167_000  # model cap
    assert trig("claude-opus-5-5", claude, env={"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "50"}) == 200_000
    assert trig("claude-opus-5-5", claude, env={"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "99"}) == 367_000   # only earlier


def test_codex(tmp_path):
    home = tmp_path / "codex"
    assert cp.codex_trigger("gpt-5.6-sol", home) == int(272_000 * 0.9)
    assert cp.codex_trigger("gpt-5.5", home) == 360_000
    home.mkdir()
    (home / "config.toml").write_text("model_auto_compact_token_limit = 200000  # set by ctxmage setup\n"
                                      "model_context_window = 1000000\n")
    assert cp.codex_trigger("gpt-5.6-sol", home) == 900_000        # setup's line ignored; the window counts
    (home / "config.toml").write_text("model_auto_compact_token_limit = 300000\n")
    assert cp.codex_trigger("gpt-5.6-sol", home) == 244_800
    assert cp.codex_trigger("openai:gpt-6.2-sol", home) == 300_000


def test_codex_baseline_uses_model_metadata(tmp_path):
    _write(tmp_path / "models_cache.json", {"models": [
        {"slug": "gpt-6.2-sol", "context_window": 500_000},
        {"slug": "custom", "context_window": 128_000, "auto_compact_token_limit": 100_000},
    ]})
    assert cp.codex_trigger("openai:gpt-6.2-sol", tmp_path) == 450_000
    assert cp.codex_trigger("openai:custom", tmp_path) == 100_000


def test_savings_reports_the_point_it_used(claude, monkeypatch):
    from ctxmage import savings
    from ctxmage.config import Config
    from ctxmage.transcript import Call
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    _write(claude / "settings.json", {"modelSettings": {"claude-opus-5-5": {"autoCompactWindow": 250_000}}})
    c = Call("m", "claude-opus-5-5", False, input_tokens=10, cache_read_input_tokens=20_000)
    assert savings.replay([c], 50_000, Config(), "claude-opus-5-5")["compact_at"] == 217_000
    assert savings.replay([c], 50_000, Config(compact_at=123_000), "claude-opus-5-5")["compact_at"] == 123_000

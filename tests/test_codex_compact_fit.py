"""Model Codex threshold checks with a carried prefix and a 1M model.

Read the real setup output. Check again after each cut, without assuming that
Codex retries immediately or emits Claude Code's thrashing error.
"""
import json
import tomllib

import pytest

from ctxmage import codex_setup


@pytest.mark.parametrize("fixed", [275_000, 190_000, 160_000, 70_000, 20_000])
@pytest.mark.parametrize("supported", [True, False])
def test_codex_leaves_conversation_room(tmp_path, fixed, monkeypatch, supported):
    monkeypatch.setenv("CTXMAGE_CODEX_GROWTH_LIMIT", "1")
    monkeypatch.setattr(codex_setup, "supports_body_scope", lambda: supported)
    monkeypatch.delenv("CTXMAGE_COMPACT_WINDOW", raising=False)
    path = tmp_path / "config.toml"
    path.write_text("model_auto_compact_token_limit = 200000  # set by ctxmage setup\n")
    codex_setup.write_compact_limit(path)
    cfg = tomllib.loads(path.read_text())
    limit = cfg.get("model_auto_compact_token_limit", 900_000)
    scope = cfg.get("model_auto_compact_token_limit_scope", "total")

    assert (scope, limit) == (("body_after_prefix", 130_000) if supported else ("total", 900_000))

    def due(growth):
        return fixed + growth >= 900_000 or (
            growth if scope == "body_after_prefix" else fixed + growth) >= limit

    growth = cuts = 0
    for _ in range(88):
        growth += 20_000
        if due(growth):
            cuts += 1
            growth = 15_000  # allow for summary and restored map
            assert not due(growth), f"still over threshold after cut at {fixed=} {limit=}"
            assert not due(growth + 40_000), "too little space for useful work"
    assert cuts > 0


@pytest.mark.parametrize("line", [
    'model_auto_compact_token_limit_scope = "total"',
    'model_auto_compact_token_limit_scope = "body_after_prefix"',
    'model_auto_compact_token_limit = 250000  # set by ctxmage setup',
])
def test_user_settings_survive_setup_and_removal(tmp_path, line):
    path = tmp_path / "config.toml"
    path.write_text(line)
    assert codex_setup.write_compact_limit(path) == "kept"
    assert codex_setup.write_compact_limit(path, remove=True) == ""
    assert path.read_text() == line


@pytest.mark.parametrize("trigger,after,warn", [
    ("auto", [270_000, 260_000], True),
    ("manual", [270_000, 260_000], False),
    ("auto", [270_000, 100_000], False),
])
def test_codex_compaction_warning_once(tmp_path, monkeypatch, capsys, trigger, after, warn):
    from ctxmage import hooks
    from ctxmage.config import Config
    from ctxmage.store import Store

    monkeypatch.setattr(hooks, "AGENT", "codex")
    path = tmp_path / "rollout-test.jsonl"
    store, cfg = Store(tmp_path), Config()
    inp = {"session_id": "test", "transcript_path": str(path)}

    def usage(key, tokens):
        with path.open("a") as f:
            f.write(json.dumps({"type": "token_usage_record", "payload": {
                "response_id": key, "usage": {"input_tokens": tokens}}}) + "\n")

    for i, tokens in enumerate(after):
        usage(f"before{i}", 275_000)
        hooks.on_pre_compact(dict(inp, trigger=trigger), store, cfg)
        assert capsys.readouterr().out == ""
        with path.open("a") as f:
            f.write('{"type":"compacted","payload":{}}\n')
        usage(f"after{i}", tokens)
    hooks.on_user_prompt(inp, store, cfg)
    assert ("two automatic Codex compactions" in capsys.readouterr().out) == warn
    hooks.on_user_prompt(inp, store, cfg)
    assert "two automatic Codex compactions" not in capsys.readouterr().out


def test_edited_budget_keeps_growth_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("CTXMAGE_CODEX_GROWTH_LIMIT", "1")
    monkeypatch.setattr(codex_setup, "supports_body_scope", lambda: True)
    monkeypatch.setenv("CTXMAGE_COMPACT_WINDOW", "145000")
    path = tmp_path / "config.toml"
    codex_setup.write_compact_limit(path)
    edited = path.read_text().replace("= 145000", "= 155000")
    path.write_text(edited)
    assert codex_setup.write_compact_limit(path) == "kept"
    codex_setup.write_compact_limit(path, remove=True)
    assert path.read_text() == edited
    assert tomllib.loads(edited)[codex_setup.COMPACT_KEY] == 155_000


def test_profile_scope_cannot_turn_growth_limit_into_total(tmp_path):
    path = tmp_path / "config.toml"
    profile = '[profiles.work]\nmodel_auto_compact_token_limit_scope = "total"\n'
    path.write_text(profile)
    assert codex_setup.write_compact_limit(path) == "kept"
    assert path.read_text() == profile


def test_scope_probe_requires_positive_evidence(monkeypatch):
    import subprocess
    from unittest.mock import Mock

    monkeypatch.setattr(codex_setup.shutil, "which", lambda _: "/fake/codex")
    run = Mock(side_effect=[
        subprocess.CompletedProcess([], 0, stderr=b""),
        subprocess.TimeoutExpired([], 5),
        subprocess.CompletedProcess([], 1, stderr=b"model_auto_compact_token_limit_scope: expected total or body_after_prefix"),
    ])
    monkeypatch.setattr(subprocess, "run", run)
    assert not codex_setup.supports_body_scope()
    assert not codex_setup.supports_body_scope()
    assert codex_setup.supports_body_scope()


@pytest.mark.parametrize("case", ["rapid", "fallback", "slow", "large_output", "manual", "new_prompt"])
def test_codex_rapid_refill_during_turn(tmp_path, monkeypatch, capsys, case):
    from ctxmage import codex_fit, hooks
    from ctxmage.config import Config
    from ctxmage.store import Store

    monkeypatch.setattr(hooks, "AGENT", "codex")
    monkeypatch.setattr(hooks.engine, "restore_after_compact", lambda *a, **kw: "map")
    path = tmp_path / "rollout.jsonl"
    path.touch()
    store = Store(tmp_path)
    inp = dict(session_id="s", transcript_path=str(path), trigger="auto", source="compact")

    def append(kind, **payload):
        with path.open("a") as f:
            f.write(json.dumps(dict(type=kind, payload=payload)) + "\n")

    for i in range(2):
        codex_fit.observe(store, inp, before=270_000)
        append("compacted")
        if case == "large_output":
            append("response_item", type="function_call_output", output="x" * 500_000)
        if case == "new_prompt":
            append("event_msg", type="user_message", message="more")
        sizes = [100_000, 130_000, 190_000, 270_000] if case == "slow" else [100_000, 270_000]
        for j, size in enumerate(sizes):
            for _ in range(2):
                append("token_usage_record", response_id=f"{i}-{j}", usage={"input_tokens": size})
                append("event_msg", type="token_count", info={"total_token_usage": {"input_tokens": j},
                       "last_token_usage": {"input_tokens": size}})
    if case == "manual":
        inp["trigger"] = "manual"
    codex_fit.observe(store, inp, before=270_000)
    if case == "fallback":
        assert "CTXMAGE_CODEX_GROWTH_LIMIT=0" in codex_fit.observe(store, inp)
        assert codex_fit.observe(store, inp) is None
        return
    hooks.on_session_start(inp, store, Config())
    output = json.loads(capsys.readouterr().out)
    context = output["hookSpecificOutput"]["additionalContext"]
    assert "map" in context
    assert ("reloaded" in context) == (case == "rapid")
    assert ("CTXMAGE_CODEX_GROWTH_LIMIT=0" in output["systemMessage"]) == (case == "rapid")
    assert codex_fit.observe(store, inp) is None

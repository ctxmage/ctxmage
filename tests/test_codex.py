"""Codex rollout reader (fixture modeled on codex-cli 0.171 rollouts from the VS Code extension)."""
from pathlib import Path

import pytest

from ctxmage import hooks
from ctxmage.transcript import api_calls, extract_turns, last_context_tokens, read_new
from ctxmage.engine import agent_of

FIX = Path(__file__).parent / "fixtures" / "codex_rollout.jsonl"


def test_turns_from_codex_rollout():
    entries, _ = read_new(FIX)
    turns, open_turn = extract_turns(entries)
    assert [t.user for t in turns] == ["Fix the failing parser test"]  # IDE preamble + env context dropped
    assert open_turn.user == "thanks, now add a docstring"
    t = turns[0]
    assert t.files == ["parser.py", "NOTES.md"]
    assert "Bash: pytest -q" in t.tools and "Edit: parser.py" in t.tools
    assert t.errors == 1
    kinds = [k for k, _, _ in t.events]
    results = [x for k, x, _ in t.events if k == "result"]
    assert any("KeyError" in r and r.startswith("ERROR") for r in results)
    assert any("3 passed" in r for r in results)              # code-mode JSON output unwrapped
    assert not any("def parse(): pass" in r for r in results)  # read-only command output skipped
    assert "doc" in kinds and "input" in kinds                 # NOTES.md prose and the code patch
    assert "Fixed: parse()" in t.render()


def test_codex_usage_splits_cached_tokens():
    entries, _ = read_new(FIX)
    calls = api_calls(entries)
    assert len(calls) == 2 and calls[0].model == "openai:gpt-6.2-sol"
    assert calls[0].input_tokens == 10000 and calls[0].cache_read_input_tokens == 20000
    assert last_context_tokens(entries) == 32000


@pytest.mark.parametrize("model,base,cached,output", [
    ("gpt-6.2-sol", 2, 0.10, 10),
    ("gpt-6.3-astra", 8, 0.40, 40),
    ("gpt-5.6-sol", 5, 0.50, 30),
])
def test_codex_stats_prices_cached_and_uncached_usage(tmp_path, model, base, cached, output):
    from pytest import approx

    from ctxmage.config import Config
    from ctxmage.engine import session_stats
    from ctxmage.store import Store

    path = tmp_path / "rollout-test.jsonl"
    path.write_text(FIX.read_text().replace("gpt-6.2-sol", model))
    stats = session_stats(Store(tmp_path), Config(), "codex", str(path))
    assert stats["usd"] == approx((12_000 * base + 50_000 * cached + 90 * output) / 1_000_000)


@pytest.mark.parametrize("restore_event", ["SessionStart", "UserPromptSubmit"])
def test_codex_restores_once_after_compaction(tmp_path, monkeypatch, restore_event):
    assert agent_of("/Users/x/.codex/sessions/2026/11/20/rollout-a.jsonl") == "codex"
    assert agent_of("/Users/x/.claude/projects/p/abc.jsonl") == "claude"
    import io, json, sys
    monkeypatch.setenv("CTXMAGE_BUILDER", "heuristic")
    def run(event, inp):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"cwd": str(tmp_path), **inp})))
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)
        hooks.main([event, "codex"])
        return out.getvalue()
    base = {"session_id": "s1", "transcript_path": str(FIX)}
    run("PreCompact", {**base, "trigger": "auto"})
    assert run("PostCompact", {**base, "trigger": "auto"}) == ""
    restore_input = {"source": "compact"} if restore_event == "SessionStart" else {"prompt": "go on"}
    out = json.loads(run(restore_event, {**base, **restore_input}))
    assert out["hookSpecificOutput"]["hookEventName"] == restore_event
    assert "Context map" in out["hookSpecificOutput"]["additionalContext"]
    assert "additionalContext" not in run("UserPromptSubmit", {**base, "prompt": "again"})


def test_split_rollout_preserves_late_evidence_and_tool_context(tmp_path):
    from ctxmage import engine
    from ctxmage.config import Config
    from ctxmage.store import Store

    lines = FIX.read_text().splitlines(keepends=True)
    read_result = next(i for i, line in enumerate(lines) if "def parse(): pass" in line)
    path = tmp_path / "rollout-test.jsonl"
    path.write_text("".join(lines[:read_result]))
    store = Store(tmp_path)
    cfg = Config()

    assert engine.build(store, cfg, "codex", str(path))["turns"] == 1
    with path.open("a") as fh:
        fh.writelines(lines[read_result:])
    assert engine.build(store, cfg, "codex", str(path))["turns"] == 1
    evidence = "\n".join(record["text"] for record in store.read_jsonl(engine.SEGMENTS))
    assert evidence.count("Fixed: parse()") == 1
    assert "   <- def parse(): pass" not in evidence
    tasks = [node for node in store.load_map().nodes.values() if node.kind == "task"]
    assert len(tasks) == 1
    assert "Fixed: parse()" in tasks[0].details
    assert engine.build(store, cfg, "codex", str(path))["turns"] == 0


def test_session_end_builds_when_background_stop_never_ran(tmp_path, monkeypatch):
    from ctxmage import engine
    from ctxmage.config import Config
    from ctxmage.store import Store

    store = Store(tmp_path)
    inp = {"cwd": str(tmp_path), "session_id": "exec-session", "transcript_path": str(FIX)}
    cfg = Config(build_min_tokens=0)
    def no_delay(_):
        raise AssertionError("SessionEnd must not spend its short deadline sleeping")
    monkeypatch.setattr(hooks.time, "sleep", no_delay)
    hooks.on_user_prompt(inp, store, cfg)
    hooks.on_session_end(inp, store, cfg)
    assert len(store.load_map().nodes) > 1
    assert "Fixed: parse()" in store.p("segments.jsonl").read_text(encoding="utf-8")
    assert engine.session_stats(store, cfg, "exec-session", str(FIX))["calls"] == 2
    assert any(r["event"] == "SessionEnd" and r["turns"] > 0 for r in store.read_jsonl("hook.log"))
    before = store.p("map.json").read_bytes()
    hooks.on_session_end(inp, store, cfg)
    assert store.p("map.json").read_bytes() == before

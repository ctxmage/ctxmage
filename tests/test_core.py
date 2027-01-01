import copy
import json

import pytest

from ctxmage import engine
from ctxmage.builders import HeuristicBuilder, update_map
from ctxmage.config import Config
from ctxmage.pricing import PRICING
from ctxmage.store import ROOT_ID, ContextMap, Store
from ctxmage.transcript import api_calls, extract_turns, last_context_tokens, read_new


class StaticBuilder:
    """Stands in for an add-on builder: returns fixed ops, or fails, without a model."""
    name = "static"

    def __init__(self, ops=None, fail=False):
        self.ops, self.fail = ops, fail

    def build(self, turn, cmap):
        if self.fail:
            raise RuntimeError("model call failed")
        return copy.deepcopy(self.ops), []


def _user(uuid, text):
    return {"type": "user", "uuid": uuid, "message": {"role": "user", "content": text}}


def _asst(uuid, mid, blocks, usage=None, sidechain=False):
    return {"type": "assistant", "uuid": uuid, "isSidechain": sidechain,
            "message": {"id": mid, "model": "claude-opus-5-5", "content": blocks,
                        "usage": usage or {"input_tokens": 2, "cache_read_input_tokens": 1000,
                                           "cache_creation_input_tokens": 100, "output_tokens": 50}}}


def _tool_result(uuid, err=False):
    return {"type": "user", "uuid": uuid,
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x",
                                                     "content": "ok", "is_error": err}]}}


TRANSCRIPT = [
    {"type": "queue-operation"},
    _user("u1", "Add rate limiting to the API <system-reminder>noise</system-reminder>"),
    _asst("a1", "m1", [{"type": "text", "text": "I'll look at the middleware."}]),
    _asst("a2", "m1", [{"type": "tool_use", "name": "Read", "input": {"file_path": "src/api.py"}}]),
    _tool_result("t1"),
    _asst("a3", "m2", [{"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q"}}],
          usage={"input_tokens": 5, "cache_read_input_tokens": 3000, "cache_creation_input_tokens": 0,
                 "output_tokens": 20}),
    _tool_result("t2", err=True),
    _asst("s1", "m9", [{"type": "text", "text": "subagent"}], sidechain=True),
    _asst("a4", "m3", [{"type": "text", "text": "Decided on a token bucket in Redis."}]),
    _user("u2", "Now write tests"),
    _asst("a5", "m4", [{"type": "text", "text": "Tests added."}]),
]


def write_transcript(tmp_path, entries, partial=False):
    p = tmp_path / "t.jsonl"
    text = "\n".join(json.dumps(e) for e in entries) + "\n"
    if partial:
        text += '{"type": "assist'
    p.write_text(text)
    return p


def test_read_new_is_incremental_and_skips_partial_line(tmp_path):
    p = write_transcript(tmp_path, TRANSCRIPT[:3], partial=True)
    entries, off = read_new(p, 0)
    assert len(entries) == 3
    again, off2 = read_new(p, off)
    assert again == [] and off2 == off


def test_claude_session_end_flushes_without_background_stop(tmp_path, monkeypatch):
    import io
    import sys
    from ctxmage import hooks

    path = write_transcript(tmp_path, TRANSCRIPT)
    monkeypatch.setenv("CTXMAGE_BUILD_MIN_TOKENS", "0")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"cwd": str(tmp_path), "session_id": "claude-exit", "transcript_path": str(path),
         "hook_event_name": "SessionEnd", "reason": "other"})))
    assert hooks.main(["SessionEnd", "claude"]) == 0
    store = Store(tmp_path)
    assert len(store.load_map().nodes) > 1
    assert any(r["event"] == "SessionEnd" and r["turns"] > 0 for r in store.read_jsonl("hook.log"))


def test_claude_plugin_flushes_synchronously_on_exit():
    from pathlib import Path
    manifest = json.loads((Path(__file__).parents[1] / "hooks/hooks.json").read_text())
    end = manifest["hooks"]["SessionEnd"][0]["hooks"][0]
    assert end["command"].endswith(" SessionEnd") and not end.get("async", False)
    assert end["timeout"] == 5
    assert manifest["hooks"]["Stop"][0]["hooks"][0]["async"] is True


def test_extract_turns_groups_and_strips_noise():
    turns, open_turn = extract_turns(TRANSCRIPT)
    assert len(turns) == 1 and open_turn.user == "Now write tests"
    t = turns[0]
    assert t.user == "Add rate limiting to the API"
    assert t.files == ["src/api.py"]
    assert "Bash: pytest -q" in t.tools
    assert t.errors == 1
    assert "subagent" not in " ".join(t.assistant)


def test_usage_deduped_by_message_id():
    calls = api_calls(TRANSCRIPT)
    assert sorted(c.message_id for c in calls) == ["m1", "m2", "m3", "m4", "m9"]
    assert last_context_tokens(TRANSCRIPT) == 1102  # m4, main chain


def test_apply_ops_validates_and_resolves_keys():
    m = ContextMap("proj")
    acc = m.apply_ops({"add": [
        {"key": "a", "kind": "topic", "topic": "Rate limiting", "details": "API needs it", "parent": "root"},
        {"key": "b", "kind": "decision", "topic": "Token bucket", "details": "Redis", "parent": "a"},
        {"key": "c", "kind": "bogus", "topic": "", "parent": "a"},
        {"key": "d", "kind": "task", "topic": "Orphan", "parent": "nope"},
    ], "link": [{"from": "b", "to": "missing", "label": "x"}]})
    assert len(acc["add"]) == 3 and len(acc["rejected"]) == 2
    ids = {a["topic"]: a["id"] for a in acc["add"]}
    assert m.nodes[ids["Token bucket"]].parent == ids["Rate limiting"]
    assert m.nodes[ids["Orphan"]].parent == ROOT_ID
    acc2 = m.apply_ops({"add": [{"key": "n", "kind": "decision", "topic": "Sliding window", "parent": ids["Rate limiting"]}],
                        "link": [{"from": "n", "to": ids["Token bucket"], "label": "supersedes"}]})
    assert m.nodes[ids["Token bucket"]].status == "superseded" and acc2["link"]
    m2 = ContextMap.from_dict(json.loads(json.dumps(m.to_dict())))
    assert m2.outline() == m.outline()


def test_update_map_falls_back_and_tracks_files():
    turns, _ = extract_turns(TRANSCRIPT)
    m = ContextMap("p")
    acc, _ = update_map(m, turns[0], StaticBuilder(fail=True))
    assert acc["fallback"] and len(acc["add"]) == 1
    files = [n for n in m.nodes.values() if n.kind == "file"]
    assert [f.topic for f in files] == ["src/api.py"]
    assert any(e.target == files[0].id and e.label == "touches" for e in m.edges)


def _cfg(**kw):
    return Config(**kw)


def test_build_is_incremental(tmp_path):
    store = Store(tmp_path / "proj")
    p = write_transcript(tmp_path, TRANSCRIPT[:9])
    s1 = engine.build(store, _cfg(), "S", str(p))
    assert s1["turns"] == 1
    assert engine.build(store, _cfg(), "S", str(p))["turns"] == 0
    p.write_text(p.read_text() + "\n".join(json.dumps(e) for e in TRANSCRIPT[9:]) + "\n")
    assert engine.build(store, _cfg(), "S", str(p))["turns"] == 1
    assert len([n for n in store.load_map().nodes.values() if n.kind == "task"]) == 2


@pytest.fixture
def big_store(tmp_path):
    store = Store(tmp_path / "proj")
    m = ContextMap("Billing service")
    ops = {"add": [], "link": []}
    for t in range(8):
        ops["add"].append({"key": f"t{t}", "kind": "topic", "topic": f"Area {t}", "details": f"area number {t}", "parent": "root"})
        for j in range(6):
            ops["add"].append({"key": f"t{t}d{j}", "kind": "decision" if j % 2 else "finding",
                               "topic": f"Item {t}.{j}", "details": f"stripe webhook retry {t} {j} " * 3, "parent": f"t{t}"})
    for i in range(0, len(ops["add"]), 12):
        m.apply_ops({"add": ops["add"][i:i + 12]})
    hit = m.apply_ops({"add": [{"key": "x", "kind": "task", "topic": "Fix idempotency keys",
                                "details": "Duplicate charges when the webhook retries", "parent": "root"}]})
    store.save_map(m)
    return store, hit["add"][0]["id"]


def test_rehydration_respects_budget_and_pins_open_tasks(big_store):
    store, task_id = big_store
    text, meta = engine.rehydration_text(store, _cfg(rehydrate_budget=600), query="idempotency")
    assert "Fix idempotency keys" in text
    assert meta["est_tokens"] < 900 and meta["nodes"] < meta["map_nodes"]
    assert len(text) <= 9500


def test_reset_then_clear_injects_once(big_store, tmp_path):
    store, _ = big_store
    p = write_transcript(tmp_path, TRANSCRIPT)
    store.write_json("last_session.json", {"session_id": "OLD", "transcript_path": str(p)})
    pending = engine.request_reset(store, _cfg(), "Area 3")
    assert pending["ctx_before"] == 1102
    text = engine.consume_pending(store, _cfg(), "NEW")
    assert text and "Current focus: Area 3" in text and (engine.ctxmage_cmd() + " recall") in text
    restore = store.p("restore.md").read_text()
    assert len(restore) >= len(text) - 100 and "Current focus: Area 3" in restore
    assert engine.consume_pending(store, _cfg(), "NEW2") is None
    rh = [r for r in store.read_jsonl("ledger.jsonl") if r["kind"] == "rehydrate"]
    assert rh[0]["from_session"] == "OLD" and rh[0]["session"] == "NEW"


@pytest.mark.parametrize("model,base,cached,write,output", [
    ("claude-opus-5-6", 4, 0.20, 5, 20),
    ("claude-sonnet-5-6", 2, 0.10, 2.50, 10),
])
def test_current_claude_models_are_priced(model, base, cached, write, output):
    m = 1_000_000
    assert PRICING.cost(model, input_tokens=m) == base
    assert PRICING.cost(model, cache_read=m) == cached
    assert PRICING.cost(model, cache_write=m) == write
    assert PRICING.cost(model, output_tokens=m) == output


def test_pricing_handles_1h_cache_writes(monkeypatch):
    # default matches Claude Code's own total_cost_usd: 1h writes at the 5-minute rate
    c = PRICING.cost("claude-opus-5-5", cache_write=1000, cache_write_1h=1000)
    assert c == pytest.approx(1000 * 5.0 / 1e6)
    monkeypatch.setenv("CTXMAGE_CACHE_1H_PUBLISHED", "1")
    c = PRICING.cost("claude-opus-5-5", cache_write=1000, cache_write_1h=1000)
    assert c == pytest.approx(1000 * 4.0 * 2 / 1e6)


def test_hook_main_never_raises(tmp_path, monkeypatch, capsys):
    import io, sys
    from ctxmage import hooks
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"cwd": str(tmp_path), "session_id": "S"})))
    assert hooks.main(["Stop"]) == 0  # missing transcript_path -> logged, not raised
    assert (tmp_path / ".ctxmage" / "errors.log").exists()


def test_harness_injected_prompts_do_not_start_turns_and_answers_are_kept():
    entries = [
        _user("u1", "Plan the plugin"),
        _asst("a1", "m1", [{"type": "tool_use", "id": "q1", "name": "AskUserQuestion", "input": {}}]),
        {"type": "user", "uuid": "r1", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "q1", "content": "Builder = background Haiku"}]}},
        {"type": "user", "uuid": "n1", "origin": {"kind": "task-notification"}, "promptSource": "system",
         "message": {"role": "user", "content": "<task-notification>done</task-notification>"}},
        _asst("a2", "m2", [{"type": "text", "text": "Plan written."}]),
    ]
    turns, open_turn = extract_turns(entries)
    assert turns == [] and open_turn.user == "Plan the plugin"
    assert open_turn.answers == ["Builder = background Haiku"]
    assert "USER DECISION: Builder = background Haiku" in open_turn.render()
    assert open_turn.assistant == ["Plan written."]


def test_long_turn_splits_into_ordered_segments():
    entries = [_user("u1", "Build it")]
    for i in range(6):
        entries.append(_asst(f"a{i}", f"m{i}", [{"type": "text", "text": f"step {i} " + "x" * 1000}]))
        entries.append(_asst(f"b{i}", f"n{i}", [{"type": "tool_use", "name": "Edit", "input": {"file_path": f"f{i}.py"}}]))
    _, t = extract_turns(entries)
    parts = t.parts(2500)
    assert len(parts) == 3 and [p.part for p in parts] == [(1, 3), (2, 3), (3, 3)]
    assert parts[0].user == "Build it" and parts[1].user.startswith("(same request, continued)")
    assert sum(len(p.files) for p in parts) == 6 and parts[2].files == ["f4.py", "f5.py"]
    assert "segment 2 of 3" in parts[1].render()


# ---- savings ----------------------------------------------------------------

from ctxmage import savings
from ctxmage.transcript import Call


def _call(i, ctx, read_frac=0.95, out=500, side=False, model="claude-opus-5-5"):
    read = int(ctx * read_frac)
    return Call(f"m{i}", model, side, input_tokens=5, cache_read_input_tokens=read,
                cache_creation_input_tokens=ctx - read - 5, output_tokens=out)


def test_replay_prices_dropped_history_as_reads_or_writes():
    cfg = Config()
    calls = [_call(0, 22_000, read_frac=0.0), _call(1, 25_000), _call(2, 28_000, read_frac=0.1),
             _call(3, 9_000, side=True)]
    r = savings.replay(calls, ctx_before=122_000, cfg=cfg, model_default="claude-opus-5-5")
    assert r["dropped"] == 100_000
    assert r["tokens_without"] - r["tokens_actual"] == 300_000      # 3 main calls x 100k; subagent unchanged
    assert r["cold_calls"] == 1                                       # call 2 missed the cache
    extra = r["usd_without"] - r["usd_actual"]
    read, write = 100_000 * 0.20 / 1e6, 100_000 * 5.00 / 1e6
    assert extra == pytest.approx(2 * read + write)


def test_replay_charges_one_compaction_when_window_would_overflow():
    cfg = Config(compact_at=180_000, compacted_tokens=25_000)
    calls = [_call(0, 20_000), _call(1, 30_000), _call(2, 60_000)]
    r = savings.replay(calls, ctx_before=170_000, cfg=cfg, model_default="claude-opus-5-5")
    assert r["compactions_avoided"] == 1          # call 1: 30k + 150k > 180k
    assert r["per_call"][2]["ctx_without"] == 60_000 + 5_000


def test_what_if_resets_at_threshold_and_saves():
    calls = [_call(i, 20_000 + i * 10_000) for i in range(12)]   # grows 20k -> 130k
    w = savings.what_if(calls, threshold=60_000, restore_tokens=2_000, model_default="claude-opus-5-5",
                        map_usd=0.01)
    assert w.resets >= 1 and w.reset_at_calls[0] == 6             # 20k base + 60k of conversation
    assert w.tokens_with_map < w.tokens_actual
    assert 0 < w.usd_with_map < w.usd_actual and w.usd_saved > 0
    assert savings.what_if(calls[:3], threshold=60_000, restore_tokens=2_000,
                           model_default="claude-opus-5-5").resets == 0


def test_project_savings_from_a_real_restore(big_store, tmp_path):
    store, _ = big_store
    old = tmp_path / "OLD.jsonl"
    old.write_text("\n".join(json.dumps(e) for e in [
        _user("u1", "Fix the webhook retries"),
        _asst("a1", "m1", [{"type": "text", "text": "ok"}],
              usage={"input_tokens": 1, "cache_read_input_tokens": 90_000, "cache_creation_input_tokens": 0,
                     "output_tokens": 10}),
    ]) + "\n")
    store.write_json("last_session.json", {"session_id": "OLD", "transcript_path": str(old)})
    p = engine.request_reset(store, _cfg(), None)
    assert p["query"] == "Fix the webhook retries" and p["ctx_before"] == 90_001
    new = tmp_path / "NEW.jsonl"
    engine.consume_pending(store, _cfg(), "NEW", str(new))
    new.write_text("\n".join(json.dumps(_asst(f"b{i}", f"n{i}", [{"type": "text", "text": "x"}],
                   usage={"input_tokens": 1, "cache_read_input_tokens": 20_000 + i * 1000,
                          "cache_creation_input_tokens": 500, "output_tokens": 100})) for i in range(5)) + "\n")
    rows = savings.project_savings(store, _cfg())
    assert len(rows) == 1 and rows[0].session == "NEW" and rows[0].calls == 5
    assert rows[0].dropped_tokens == 90_001 - 20_501
    assert rows[0].usd_saved > 0
    assert "total" in savings.format_report(rows, _cfg(), details=True)
    short = savings.format_report(rows, _cfg())
    assert "Without ctxmage" in short and "lower cost" in short
    assert short.startswith(f"ctxmage saved ${rows[0].usd_saved:.2f} in this project")
    assert "$ compact" not in short and "Map building" not in short   # itemised costs only with --details


def test_nudge_and_what_if_ignore_the_fixed_base(tmp_path):
    store = Store(tmp_path / "proj")
    def t(ctxs):
        p = tmp_path / f"s{len(ctxs)}.jsonl"
        p.write_text("\n".join(json.dumps(_asst(f"a{i}", f"m{i}", [{"type": "text", "text": "x"}],
                     usage={"input_tokens": 0, "cache_read_input_tokens": c, "cache_creation_input_tokens": 0,
                            "output_tokens": 1})) for i, c in enumerate(ctxs)) + "\n")
        return p
    cfg = Config(nudge_threshold=60_000)
    assert engine.nudge(store, cfg, "A", str(t([66_000, 90_000]))) is None          # 24k of conversation
    msg = engine.nudge(store, cfg, "B", str(t([66_000, 90_000, 130_000])))
    assert msg and "~64k tokens (plus ~66k fixed)" in msg
    assert engine.nudge(store, cfg, "B", str(tmp_path / "s3.jsonl")) is None         # once per level
    calls = [_call(i, 66_000 + i * 5_000) for i in range(20)]
    w = savings.what_if(calls, threshold=60_000, restore_tokens=2_000, model_default="claude-opus-5-5")
    assert w.reset_at_calls == [12]                                                  # 66k + 60k


def test_stop_hook_builds_only_past_build_min_tokens(tmp_path, monkeypatch):
    from ctxmage import hooks
    monkeypatch.setattr(hooks.time, "sleep", lambda s: None)
    big = {"input_tokens": 2, "cache_read_input_tokens": 40_000, "cache_creation_input_tokens": 0, "output_tokens": 5}
    grown = TRANSCRIPT[:-1] + [_asst("a5", "m4", [{"type": "text", "text": "Tests added."}], usage=big)]
    cfg = _cfg(build_min_tokens=30_000)

    def stop(store, sid, entries):
        p = tmp_path / f"{sid}.jsonl"
        p.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
        hooks.on_stop({"session_id": sid, "transcript_path": str(p)}, store, cfg)
        return store.read_jsonl("hook.log")[-1]

    store = Store(tmp_path / "proj")
    short = stop(store, "SHORT", TRANSCRIPT)                     # ~0 tokens above the base
    assert short["skipped"] and short["convo_tokens"] == 0
    assert not store.load_map().nodes or len(store.load_map().nodes) == 1   # root only, nothing built
    assert "SHORT" not in (store.read_json("cursors.json", {}) or {})
    long = stop(store, "LONG", grown)                            # ~39k above the base: builds,
    assert "skipped" not in long and long["turns"] == 2          # catching up every turn so far
    # once built, a session keeps building after a compact shrinks it below the gate
    after = stop(store, "LONG", grown + [_user("u3", "And docs"), _asst("a6", "m5", [{"type": "text", "text": "Docs."}])])
    assert "skipped" not in after
    # 0 turns the gate off: every turn builds, as before
    cfg.build_min_tokens = 0
    assert "skipped" not in stop(Store(tmp_path / "p2"), "SHORT", TRANSCRIPT)


def test_reset_builds_a_session_the_gate_skipped(big_store, tmp_path):
    store, _ = big_store
    p = write_transcript(tmp_path, TRANSCRIPT)
    assert not engine.should_build(store, _cfg(build_min_tokens=30_000), "OLD", str(p))[0]
    store.write_json("last_session.json", {"session_id": "OLD", "transcript_path": str(p)})
    engine.request_reset(store, _cfg(build_min_tokens=30_000), None)
    assert "OLD" in (store.read_json("cursors.json", {}) or {})  # the reset caught the map up first


def test_builder_sees_result_excerpts_but_not_file_contents():
    entries = [
        _user("u1", "Run the sweep"),
        _asst("a1", "m1", [{"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "make sweep"}}]),
        {"type": "user", "uuid": "r1", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "b1", "content": "run_d1 recall@500 = 0.83\n" + "x" * 5000}]}},
        _asst("a2", "m2", [{"type": "tool_use", "id": "f1", "name": "Read", "input": {"file_path": "src/big.py"}}]),
        {"type": "user", "uuid": "r2", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "f1", "content": "def secret_code(): ..."}]}},
    ]
    _, t = extract_turns(entries)
    out = t.render()
    assert "-> Bash: make sweep" in out and "<- run_d1 recall@500 = 0.83" in out
    assert "chars cut" in out and "secret_code" not in out
    assert len(out) < 2000


def test_build_writes_evidence_and_recall_finds_it(tmp_path):
    import json as _j
    from ctxmage import engine
    from ctxmage.config import Config
    from ctxmage.recall import node_evidence, recall
    from ctxmage.store import Store
    tr = tmp_path / "t.jsonl"
    rows = [
        {"type": "user", "uuid": "u1", "message": {"role": "user", "content": "run the sweep"}},
        {"type": "assistant", "uuid": "a1", "message": {"id": "m1", "content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "python sweep.py"}}]}},
        {"type": "user", "uuid": "r1", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1",
            "content": "D_vector_path plain 83% at 250 tokens, 96% at 500; B_vector 65% / 78%"}]}},
        {"type": "assistant", "uuid": "a2", "message": {"id": "m2", "content": [
            {"type": "text", "text": "Sweep done."}]}},
    ]
    tr.write_text("\n".join(_j.dumps(r) for r in rows) + "\n")
    store = Store(tmp_path / "proj")
    fake = StaticBuilder({"add": [{"key": "k1", "kind": "finding", "topic": "Equal-budget sweep",
                                   "details": "Vector with path won.", "parent": "root"}]})
    engine.build(store, Config(), "sess1234", str(tr), builder=fake)
    segs = store.read_jsonl("segments.jsonl")
    assert len(segs) == 1 and "83% at 250" in segs[0]["text"]
    node = next(n for n in store.load_map().nodes.values() if n.topic == "Equal-budget sweep")
    assert f"seg:{segs[0]['id']}" in node.evidence
    text, meta = recall(store, "equal-budget sweep 250 tokens D_vector_path", 1000)
    assert "83% at 250" in text and meta["passages"] >= 1
    assert "83%" in node_evidence(store, node.id)


def test_policy_simulation():
    from ctxmage.config import Config
    from ctxmage.policies import simulate
    cfg = Config(main_model="claude-opus-5-5", compact_at=180_000, compacted_tokens=20_000)
    steps = [(10_000, False, True)] * 40          # 400k of growth, warm cache
    c = simulate(steps, 20_000, cfg, policy="compact")
    m = simulate(steps, 20_000, cfg, policy="map@50k", threshold=50_000, restore=5_000, segments=40)
    assert c.events == 2 and m.events >= 7
    assert m.tokens < c.tokens and m.usd < c.usd
    assert m.restored_calls > c.restored_calls


def test_long_tool_inputs_and_keywords_reach_recall(tmp_path, monkeypatch):
    import json as _j
    from ctxmage import engine
    from ctxmage.config import Config
    from ctxmage.recall import recall
    from ctxmage.store import Store
    monkeypatch.setenv("CTXMAGE_RECALL_EMBED", "0")   # deterministic, offline
    script = "cat > cap.js <<'JS'\n" + "// setup\n" * 30 + "viewport: { width: 390, height: 844 }, deviceScaleFactor: 2.77\nJS"
    rows = [
        {"type": "user", "uuid": "u1", "message": {"role": "user", "content": "capture the phone screens"}},
        {"type": "assistant", "uuid": "a1", "message": {"id": "m1", "content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": script}},
            {"type": "tool_use", "id": "t2", "name": "Edit", "input": {
                "file_path": "/r/retrieval.py", "old_string": "promoted first", "new_string": "pure score order"}}]}},
    ]
    tr = tmp_path / "t.jsonl"
    tr.write_text("\n".join(_j.dumps(r) for r in rows) + "\n")
    store = Store(tmp_path / "proj")
    fake = StaticBuilder({"add": [{"key": "k1", "kind": "finding", "topic": "Runner metric collision",
                                   "details": "context_nodes overwrote the id list.",
                                   "keywords": "bug broke crash fix", "parent": "root"}]})
    engine.build(store, Config(), "sess1234", str(tr), builder=fake)
    seg = store.read_jsonl("segments.jsonl")[0]["text"]
    assert "deviceScaleFactor: 2.77" in seg                 # beyond the 160-char brief
    assert "- promoted first" in seg and "+ pure score order" in seg   # code edit kept
    node = next(n for n in store.load_map().nodes.values() if n.topic == "Runner metric collision")
    assert node.keywords == "bug broke crash fix"
    text, _ = recall(store, "what bug broke the run?", 800)
    assert "Runner metric collision" in text                # found only through its keywords


def test_compact_restores_map_and_reports_compact_cost_separately(big_store, tmp_path):
    store, _ = big_store
    u = lambda i, ctx: _asst(f"a{i}", f"m{i}", [{"type": "text", "text": "x"}],
                             usage={"input_tokens": 1, "cache_read_input_tokens": ctx,
                                    "cache_creation_input_tokens": 0, "output_tokens": 50})
    t = tmp_path / "S.jsonl"
    before = [_user("u1", "Fix the webhook retries"), u(1, 150_000)]
    t.write_text("\n".join(json.dumps(e) for e in before) + "\n")
    engine.note_precompact(store, _cfg(), "S", str(t), "auto")
    text = engine.restore_after_compact(store, _cfg(), "S", str(t))
    assert text and (engine.ctxmage_cmd() + " recall") in text
    assert "short" in engine.compact_instructions(store, _cfg())
    summary = {"type": "user", "uuid": "c1", "isCompactSummary": True,
               "message": {"role": "user", "content": "This session is being continued from a previous "
                                                       "conversation. " + "y" * 3600}}
    after = [summary] + [u(10 + i, 30_000 + i * 1000) for i in range(4)]
    t.write_text("\n".join(json.dumps(e) for e in before + after) + "\n")
    rows = savings.project_savings(store, _cfg())
    assert len(rows) == 1 and rows[0].mode == "compact" and rows[0].calls == 4   # only calls after the compact
    assert rows[0].dropped_tokens == 150_001 - 30_001
    assert rows[0].usd_compact == pytest.approx(savings.compact_call_usd(150_001, int(len(summary["message"]["content"]) / 3.6),
                                                                         "claude-opus-5-5"))
    assert rows[0].usd_saved == pytest.approx(rows[0].usd_without - rows[0].usd_actual - rows[0].usd_map
                                              - rows[0].usd_compact)
    rep = savings.format_report(rows, _cfg(), details=True)
    assert "$ compact" in rep and "compact" in rep.splitlines()[4]


def test_hook_session_start_handles_compact(big_store, tmp_path, monkeypatch, capsys):
    import io, sys
    from ctxmage import hooks
    store, _ = big_store
    t = write_transcript(tmp_path, TRANSCRIPT)
    monkeypatch.setattr(engine, "open_store", lambda d: (store, _cfg()))
    for src, expect in (("resume", False), ("compact", True)):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
            {"cwd": str(tmp_path), "session_id": "S", "transcript_path": str(t), "source": src})))
        assert hooks.main(["SessionStart"]) == 0
        out = capsys.readouterr().out
        assert bool(out) == expect
    assert "additionalContext" in out


def test_minimal_compact_asks_for_one_sentence_and_restore_points_to_recall(big_store, tmp_path):
    store, _ = big_store
    cfg = _cfg(compact_summary="minimal")
    ins = engine.compact_instructions(store, cfg)
    assert engine.MINIMAL_SUMMARY in ins and "# Context map" not in ins    # no map text in the prompt
    t = tmp_path / "S.jsonl"
    t.write_text(json.dumps(_user("u1", "Fix the webhook retries")) + "\n")
    engine.note_precompact(store, cfg, "S", str(t), "auto")
    text = engine.restore_after_compact(store, cfg, "S", str(t))
    assert text.startswith("The compact summary above is deliberately a single sentence")
    assert "recall" in text and "# Context map" in text and len(text) < 10_000


def test_prompt_only_batch_matches_complete_transcript(tmp_path):
    split = Store(tmp_path / "split")
    complete = Store(tmp_path / "complete")
    p = write_transcript(tmp_path, TRANSCRIPT[:2])
    assert engine.build(split, _cfg(), "S", str(p))["turns"] == 0

    write_transcript(tmp_path, TRANSCRIPT)
    assert engine.build(split, _cfg(), "S", str(p))["turns"] == 2
    assert engine.build(complete, _cfg(), "S", str(p))["turns"] == 2
    assert [r["text"] for r in split.read_jsonl(engine.SEGMENTS)] == [
        r["text"] for r in complete.read_jsonl(engine.SEGMENTS)
    ]


def test_stop_fallback_is_indexed_once_when_transcript_catches_up(tmp_path):
    store = Store(tmp_path / "proj")
    p = write_transcript(tmp_path, TRANSCRIPT[:2])
    answer = "Verified result is 42"
    assert engine.build(store, _cfg(), "S", str(p), answer)["turns"] == 1
    write_transcript(tmp_path, TRANSCRIPT[:2] + [_asst("late", "m1", [{"type": "text", "text": answer}])])
    assert engine.build(store, _cfg(), "S", str(p))["turns"] == 0
    assert [r["text"].count(answer) for r in store.read_jsonl(engine.SEGMENTS)] == [1]


def test_reset_requests_are_scoped_to_session_and_agent(big_store, tmp_path):
    store, _ = big_store
    claude = write_transcript(tmp_path, TRANSCRIPT)
    codex = tmp_path / "rollout-other.jsonl"
    codex.touch()
    cfg = _cfg()
    engine.request_reset(store, cfg, "Area 3", session_id="claude-source", transcript_path=str(claude))
    engine.request_reset(store, cfg, "Area 4", session_id="codex-source", transcript_path=str(codex))

    unrelated = engine.restore_after_compact(store, cfg, "claude-other", str(claude))
    wrong_agent = engine.restore_after_compact(store, cfg, "claude-source", str(codex))
    assert "Current focus:" not in unrelated
    assert "Current focus:" not in wrong_agent
    assert engine.consume_pending(store, cfg, "codex-source", str(codex)) is None

    compact = engine.restore_after_compact(store, cfg, "claude-source", str(claude))
    startup = engine.consume_pending(store, cfg, "codex-new", str(codex))
    assert "Current focus: Area 3" in compact
    assert "Current focus: Area 4" in startup
    assert engine.consume_pending(store, cfg, "codex-next", str(codex)) is None


class _EP:
    def __init__(self, name, factory):
        self.name, self._factory = name, factory

    def load(self):
        return self._factory


def _broken(cfg):
    raise RuntimeError("no credentials")


@pytest.mark.parametrize("installed,expect,noted", [
    ([], "heuristic", False),                                                  # public install
    ([_EP("llm", lambda cfg: StaticBuilder({"add": []}))], "static", False),   # an add-on builder
    ([_EP("llm", _broken)], "heuristic", True),                                # add-on can't run here
])
def test_builder_comes_from_installed_addons(tmp_path, monkeypatch, installed, expect, noted):
    from ctxmage import builders
    monkeypatch.setattr(builders, "registered", lambda: {ep.name: ep for ep in installed})
    builder, note = builders.builder_for(Config())
    assert builder.name == expect and bool(note) == noted
    if noted:
        assert "no credentials" in note


def test_unknown_config_keys_reach_addons(tmp_path, monkeypatch):
    from ctxmage.config import load_config
    monkeypatch.delenv("CTXMAGE_REHYDRATE_BUDGET", raising=False)
    (tmp_path / "config.toml").write_text('rehydrate_budget = 3000\nselector = "graph_expand"\nbuilder_provider = "openai"\n')
    cfg = load_config(tmp_path)
    assert cfg.rehydrate_budget == 3000
    assert cfg.extra == {"selector": "graph_expand", "builder_provider": "openai"}


def test_heuristic_keeps_standing_rules_from_any_line():
    from ctxmage.builders.heuristic import standing_rules
    prompt = ("Set up the test harness for the parser.\n"
              "From now on every new test file must start with a header comment naming the module.\n"
              "Also, never commit generated fixtures. The old runner is flaky, it never works on CI.\n"
              "<system-reminder>always use tabs</system-reminder>")
    rules = standing_rules(prompt)
    assert rules == ["From now on every new test file must start with a header comment naming the module.",
                     "Also, never commit generated fixtures."]   # not "it never works", not the reminder


def test_rules_become_nodes_once_and_ride_every_restore(tmp_path):
    rows = [
        {"type": "user", "uuid": "u1", "message": {"role": "user", "content":
            "Add a CSV export.\nGoing forward, always end each file with a trailing newline."}},
        {"type": "assistant", "uuid": "a1", "message": {"id": "m1", "content": [{"type": "text", "text": "Export added."}]}},
        {"type": "user", "uuid": "u2", "message": {"role": "user", "content":
            "Now add JSON export. Going forward, always end each file with a trailing newline."}},
        {"type": "assistant", "uuid": "a2", "message": {"id": "m2", "content": [{"type": "text", "text": "Done."}]}},
    ]
    tr = tmp_path / "t.jsonl"
    tr.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    store = Store(tmp_path / "proj")
    cfg = Config(build_min_tokens=0)
    engine.build(store, cfg, "sess1234", str(tr))
    cmap = store.load_map()
    rules = [n for n in cmap.nodes.values() if n.topic.startswith("Rule: ")]
    assert len(rules) == 1 and rules[0].kind == "decision"
    for i in range(30):                                   # bury it under unrelated, newer work
        cmap.apply_ops({"add": [{"kind": "task", "topic": f"Tune query {i}", "details": "x" * 200,
                                 "parent": "root"}]}, session="s2", evidence=[])
    store.save_map(cmap)
    text, _ = engine.rehydration_text(store, cfg, focus=None)
    assert "trailing newline" in text


def test_version_names_the_installed_edition(monkeypatch, capsys):
    import ctxmage
    from ctxmage import cli
    monkeypatch.setattr(ctxmage, "edition", lambda: ("ctxmage", ctxmage.__version__))
    assert cli.main(["version"]) == 0
    assert capsys.readouterr().out.strip() == f"ctxmage {ctxmage.__version__}"
    monkeypatch.setattr(ctxmage, "edition", lambda: ("ctxmage pro", "2.0.0"))
    cli.main(["version"])
    assert capsys.readouterr().out.strip() == f"ctxmage pro 2.0.0 (ctxmage {ctxmage.__version__})"


def test_star_line_once_only_after_a_clear_saving(monkeypatch):
    from types import SimpleNamespace
    from ctxmage import savings
    from ctxmage.config import Config

    def row(without, actual):
        return savings.SessionSavings("s", "", calls=10, usd_without=without, usd_actual=actual)

    cfg = Config()
    assert savings.star_line([row(10, 2)] * 2, cfg) == ""                 # too few restores
    assert savings.star_line([row(1, 0.5)] * 3, cfg) == ""                # under $5
    assert savings.star_line([row(100, 90)] * 3, cfg) == ""               # $30 but only 10%
    assert savings.star_line([row(10, 2)] * 3, Config(star_hint=False)) == ""
    line = savings.star_line([row(10, 2)] * 3, cfg)
    assert "$24 (80%)" in line and "3 restores" in line and savings.STAR_URL in line
    assert savings.star_line([row(10, 2)] * 3, cfg) == ""                 # never twice
    from ctxmage.telemetry import state_dir
    (state_dir() / savings.STAR_STATE).unlink()
    sub = savings.star_line([row(10, 2)] * 3, cfg, SimpleNamespace(kind="subscription"))
    assert "80% of your plan's usage" in sub and "$" not in sub.split("http")[0]

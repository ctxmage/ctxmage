import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from ctxmage import engine, hooks, cli
from ctxmage.config import Config
from ctxmage.pricing import Usage
from ctxmage.store import Store


def append_turn(path, name):
    with path.open("a") as f:
        for role in ("user", "assistant"):
            f.write(json.dumps({"type": role, "uuid": role + name,
                                "message": {"role": role, "content": name}}) + "\n")


class Builder:
    def __init__(self, barrier=None):
        self.calls = []
        self.barrier = barrier

    def build(self, turn, cmap):
        self.calls.append(turn.user)
        if self.barrier:
            self.barrier.wait(timeout=4)
        return {"add": [{"topic": turn.user}]}, [Usage("mock", "test", usd=1)]


def test_parallel_builds_and_duplicate_hooks(tmp_path):
    store = Store(tmp_path)
    builder = Builder(threading.Barrier(2))
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = []
        for sid in ("sameprefix1", "sameprefix2"):
            path = tmp_path / sid
            append_turn(path, sid)
            for _ in range(2):
                jobs.append(pool.submit(engine.build, store, Config(), sid, str(path), builder=builder))
        assert sum(job.result()["usd"] for job in jobs) == 2
    assert sorted(builder.calls) == ["sameprefix1", "sameprefix2"]
    assert len(store.load_map().nodes) == 3
    assert len({seg["id"] for seg in store.read_jsonl(engine.SEGMENTS)}) == 2
    assert len(store.read_jsonl("ledger.jsonl")) == 2


def test_retry_does_not_rebill_completed_segments(tmp_path, monkeypatch):
    path = tmp_path / "log"
    store, builder = Store(tmp_path), Builder()
    append_turn(path, "one")
    append_turn(path, "two")
    original = store.save_map

    def interrupt(cmap):
        original(cmap)
        raise InterruptedError()

    monkeypatch.setattr(store, "save_map", interrupt)
    with pytest.raises(InterruptedError):
        engine.build(store, Config(), "a", str(path), builder=builder)
    monkeypatch.setattr(store, "save_map", original)
    append_turn(path, "three")
    engine.build(store, Config(), "a", str(path), builder=builder)
    assert builder.calls == ["one", "two", "three"]
    assert len(store.read_jsonl("ledger.jsonl")) == len(store.read_jsonl(engine.SEGMENTS)) == 3
    assert len(store.load_map().nodes) == 4


def test_repeated_hook_errors_warn_once_and_recover(tmp_path, monkeypatch, capsys):
    import io
    import sys
    def fail(*args):
        raise RuntimeError("private transcript content")
    def run(event):
        inp = {"session_id": "s", "cwd": str(tmp_path), "transcript_path": str(tmp_path / "log")}
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(inp)))
        hooks.main([event, "codex"])
        return capsys.readouterr().out
    with monkeypatch.context() as patch:
        patch.setitem(hooks.HANDLERS, "Stop", fail)
        for _ in range(3):
            assert run("Stop") == ""
        assert "ctxmage doctor" in run("UserPromptSubmit")
        assert "ctxmage doctor" not in run("UserPromptSubmit")
        cli.main(["--project", str(tmp_path), "doctor"])
        report = capsys.readouterr().out
        assert "Stop" in report and "private transcript" not in report
    run("Stop")
    cli.main(["--project", str(tmp_path), "doctor"])
    assert "No unresolved" in capsys.readouterr().out


def test_interrupted_provider_call_finishes_locally(tmp_path):
    store, path = Store(tmp_path), tmp_path / "log"
    append_turn(path, "one")
    class Interrupted:
        def build(self, turn, cmap):
            raise KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        engine.build(store, Config(), "same", str(path), builder=Interrupted())
    builder = Builder()
    summary = engine.build(store, Config(), "same", str(path), builder=builder)
    assert not builder.calls and summary["fallbacks"] == 1
    assert len(store.load_map().nodes) == 2


def test_concurrent_update_cannot_overwrite_newer_details(tmp_path):
    store, path = Store(tmp_path), tmp_path / "log"
    append_turn(path, "one")
    base = store.load_map()
    node = base.apply_ops({"add": [{"topic": "start"}]})["add"][0]["id"]
    store.save_map(base)

    class Concurrent:
        def build(self, turn, cmap):
            with store.lock():
                other = store.load_map()
                other.nodes[node].details = "new"
                store.save_map(other)
            return {"update": [{"id": node, "details": "stale"}], "add": [{"topic": "keep"}]}, []

    engine.build(store, Config(), "a", str(path), builder=Concurrent())
    result = store.load_map()
    assert result.nodes[node].details == "new"
    assert any(n.topic == "keep" for n in result.nodes.values())
    assert store.read_jsonl("ops.jsonl")[0]["conflicts"] == [node]


def test_session_notices_are_independent(tmp_path):
    from ctxmage import claude_fit
    store = Store(tmp_path)
    for sid in ("a", "b"):
        claude_fit.note(store, sid, 275000, (200000, 450000), False)
    for sid in ("a", "b"):
        assert "450K" in claude_fit.take_note(store, sid)
        assert not claude_fit.take_note(store, sid)


def test_partial_log_commit_reuses_provider_result(tmp_path, monkeypatch):
    store, path, builder = Store(tmp_path), tmp_path / "log", Builder()
    append_turn(path, "one")
    append = store.append_jsonl
    def interrupted(name, row):
        if name == "ledger.jsonl":
            raise InterruptedError()
        append(name, row)
    monkeypatch.setattr(store, "append_jsonl", interrupted)
    with pytest.raises(InterruptedError):
        engine.build(store, Config(), "session", str(path), builder=builder)
    monkeypatch.setattr(store, "append_jsonl", append)
    engine.build(store, Config(), "session", str(path), builder=builder)
    assert builder.calls == ["one"]
    for name in ("ledger.jsonl", "ops.jsonl", "segments.jsonl"):
        assert len(store.read_jsonl(name)) == 1


def test_doctor_works_when_project_config_is_broken(tmp_path, capsys, monkeypatch):
    import io
    import sys
    store = Store(tmp_path)
    store.dir.mkdir()
    store.p("config.toml").write_text("broken = [")
    for i in range(3):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"cwd": str(tmp_path), "session_id": "s"})))
        hooks.main(["UserPromptSubmit", "claude"])
    assert capsys.readouterr().out.count("ctxmage doctor") == 1
    cli.main(["--project", str(tmp_path), "doctor"])
    assert "TOMLDecodeError" in capsys.readouterr().out


@pytest.mark.parametrize("replacement", ["new", "x", "a longer turn"])
@pytest.mark.parametrize("published", [False, True])
def test_rewrite_during_interrupted_build(tmp_path, monkeypatch, replacement, published):
    store, path, builder = Store(tmp_path), tmp_path / "log", Builder()
    append_turn(path, "keep")
    append_turn(path, "old")
    save = store.save_map

    def interrupt(cmap):
        if len(builder.calls) == 2:
            if published:
                save(cmap)
            raise InterruptedError()
        save(cmap)

    monkeypatch.setattr(store, "save_map", interrupt)
    with pytest.raises(InterruptedError):
        engine.build(store, Config(), "s", str(path), builder=builder)
    monkeypatch.setattr(store, "save_map", save)
    path.write_text("")
    append_turn(path, "keep")
    append_turn(path, replacement)
    engine.build(store, Config(), "s", str(path), builder=builder)
    assert engine.build(store, Config(), "s", str(path), builder=builder)["turns"] == 0
    assert builder.calls == ["keep", "old", replacement]
    rows = store.read_jsonl(engine.SEGMENTS)
    evidence = {"seg:" + row["id"]: row["text"] for row in rows}
    assert len(evidence) == len(rows) == 2 + int(published)
    for node in store.load_map().nodes.values():
        if node.id != "root":
            assert evidence[node.evidence[0]].startswith("USER: " + node.topic + "\n")
    assert len(store.read_jsonl("ledger.jsonl")) == 3
    assert not store.p(store.session_file("s", "build.json")).exists()


@pytest.mark.parametrize("event", ["Stop", "SessionEnd", "PreCompact"])
def test_busy_hook_returns_before_slow_build(tmp_path, monkeypatch, event):
    store, path = Store(tmp_path), tmp_path / "log"
    append_turn(path, "first")
    engine.build(store, Config(), "s", str(path), builder=Builder())
    append_turn(path, "second")
    started, release = threading.Event(), threading.Event()

    class Slow(Builder):
        def build(self, turn, cmap):
            started.set()
            release.wait(5)
            return super().build(turn, cmap)

    monkeypatch.setattr(hooks, "AGENT", "codex")
    inp = {"session_id": "s", "transcript_path": str(path), "trigger": "auto"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        job = pool.submit(engine.build, store, Config(), "s", str(path), builder=Slow())
        try:
            assert started.wait(2)
            pool.submit(hooks.HANDLERS[event], inp, store, Config(build_min_tokens=0)).result(timeout=3)
            assert not job.done()
            assert len(store.load_map().nodes) == 2
        finally:
            release.set()
        assert job.result()["turns"] == 1
    assert len(store.read_jsonl("ledger.jsonl")) == 2


def test_truncated_batch_retains_prior_cursor(tmp_path, monkeypatch):
    store, path, builder = Store(tmp_path), tmp_path / "log", Builder()
    append_turn(path, "prior")
    engine.build(store, Config(), "s", str(path), builder=builder)
    prior = path.read_bytes()
    append_turn(path, "stale")
    with monkeypatch.context() as patch:
        def interrupt(*args):
            raise InterruptedError()
        patch.setattr(store, "save_map", interrupt)
        with pytest.raises(InterruptedError):
            engine.build(store, Config(), "s", str(path), builder=builder)
    path.write_bytes(prior)
    assert engine.build(store, Config(), "s", str(path), builder=builder)["recovered_rewrite"]
    assert not store.p(store.session_file("s", "build.json")).exists()
    append_turn(path, "latest")
    engine.build(store, Config(), "s", str(path), builder=builder)
    assert builder.calls == ["prior", "stale", "latest"]
    assert [row["id"] for row in store.read_jsonl(engine.SEGMENTS)] == ["s.1", "s.2"]


def test_busy_claude_precompact_uses_last_committed_map(tmp_path, monkeypatch, capsys):
    store, path = Store(tmp_path), tmp_path / "log"
    append_turn(path, "available")
    engine.build(store, Config(), "s", str(path), builder=Builder())
    monkeypatch.setattr(hooks, "AGENT", "claude")
    with store.lock(store.session_file("s", "build.lock")):
        hooks.on_pre_compact({"session_id": "s", "transcript_path": str(path), "trigger": "manual"},
                             store, Config())
    assert "available" in capsys.readouterr().out
    assert store.read_jsonl("hook.log")[-1]["skipped"] == "build_in_progress"


@pytest.mark.parametrize("mode", ["grew", "fallback", "restore"])
def test_active_build_catches_last_turn(tmp_path, monkeypatch, mode):
    store, path = Store(tmp_path), tmp_path / "log"
    append_turn(path, "first")
    started, release = threading.Event(), threading.Event()

    class Slow(Builder):
        def build(self, turn, cmap):
            started.set()
            release.wait(6)
            return super().build(turn, cmap)

    builder = Slow()
    monkeypatch.setattr(hooks, "AGENT", "codex")
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(engine.build, store, Config(), "s", str(path), builder=builder)
        try:
            assert started.wait(2)
            if mode == "fallback":
                with path.open("a") as f:
                    f.write('{"type":"user","uuid":"final","message":{"content":"last question"}}\n')
                result = engine.build(store, Config(), "s", str(path), "late reply", lock_timeout=0)
                assert result["skipped"] == "build_in_progress"
            else:
                append_turn(path, "last question")
            if mode == "restore":
                inp = {"session_id": "s", "transcript_path": str(path), "trigger": "auto"}
                hooks.on_pre_compact(inp, store, Config())
                text = engine.restore_after_compact(store, Config(), "s", str(path), agent="codex")
                assert "last question" in text
                assert len(store.load_map().nodes) == 1
        finally:
            release.set()
        job.result()
    assert builder.calls == ["first", "last question"]
    if mode == "fallback":
        assert "late reply" in store.read_jsonl(engine.SEGMENTS)[-1]["text"]
    assert engine.build(store, Config(), "s", str(path), builder=builder)["turns"] == 0


def test_rewritten_prefix_reuses_historical_segments(tmp_path, monkeypatch):
    store, path, builder = Store(tmp_path), tmp_path / "log", Builder()
    append_turn(path, "unchanged")
    append_turn(path, "old")
    engine.build(store, Config(), "s", str(path), builder=builder)
    append_turn(path, "stale")
    def interrupt(*args):
        raise InterruptedError()
    with monkeypatch.context() as patch:
        patch.setattr(store, "save_map", interrupt)
        with pytest.raises(InterruptedError):
            engine.build(store, Config(), "s", str(path), builder=builder)
    path.write_text("")
    append_turn(path, "unchanged")
    append_turn(path, "new")
    append_turn(path, "fresh")
    engine.build(store, Config(), "s", str(path), builder=builder)
    assert builder.calls == ["unchanged", "old", "stale", "new", "fresh"]
    assert len(store.read_jsonl("ledger.jsonl")) == 5
    assert len(store.read_jsonl(engine.SEGMENTS)) == 4


def test_queued_fallbacks_stay_with_their_prompts(tmp_path):
    store, path = Store(tmp_path), tmp_path / "log"
    with store.lock(store.session_file("s", "build.lock")):
        for i in range(2):
            with path.open("a") as f:
                f.write(json.dumps({"type": "user", "uuid": str(i),
                                    "message": {"content": f"question {i}"}}) + "\n")
            engine.build(store, Config(), "s", str(path), f"answer {i}", lock_timeout=0)
    # A replacement process drains both requests even if the original owner exited.
    engine.build(store, Config(), "s", str(path), builder=Builder())
    rows = store.read_jsonl(engine.SEGMENTS)
    assert len(rows) == 2
    for i, row in enumerate(rows):
        assert f"question {i}" in row["text"] and f"answer {i}" in row["text"]


def test_partial_line_does_not_repeat_mapped_turn(tmp_path):
    store, path, cfg = Store(tmp_path), tmp_path / "log", Config()
    append_turn(path, "already mapped")
    engine.build(store, cfg, "s", str(path), builder=Builder())
    with path.open("a") as f:
        f.write('{"type":"user","message":{"content":"next')
    engine.note_precompact(store, cfg, "s", str(path), "auto")
    with path.open("a") as f:
        f.write(' turn"}}\n')
    text = engine.restore_after_compact(store, cfg, "s", str(path))
    assert "already mapped" in text
    assert "still being mapped" not in text
    assert "next turn" not in text


@pytest.mark.parametrize("summary", ["short", "minimal"])
def test_restore_preserves_whole_map_lines_and_latest_excerpt(tmp_path, summary):
    store, path = Store(tmp_path), tmp_path / "log"
    cfg = Config(compact_summary=summary, rehydrate_max_chars=1500)
    for i in range(12):
        append_turn(path, f"mapped task {i} " + "x" * 60)
    engine.build(store, cfg, "s", str(path), builder=Builder())
    for i in range(3):
        append_turn(path, f"pending {i} " + "y" * 90)
    engine.note_precompact(store, cfg, "s", str(path), "auto")
    text = engine.restore_after_compact(store, cfg, "s", str(path))
    full = store.p(engine.RESTORE_FILE).read_text()
    assert len(text) <= cfg.rehydrate_max_chars
    assert "Assistant: pending 2 " + "y" * 90 in text
    assert "mapped task" in text
    assert text.endswith("…[truncated to fit]")
    assert all(line in full.splitlines() for line in text.splitlines() if "mapped task" in line)
    assert store.read_jsonl("ledger.jsonl")[-1]["chars"] == len(text)


def test_restore_drops_excerpt_when_only_map_fits(tmp_path):
    store, path, cfg = Store(tmp_path), tmp_path / "log", Config()
    append_turn(path, "keep this map entry")
    engine.build(store, cfg, "s", str(path), builder=Builder())
    expected = engine.restore_after_compact(store, cfg, "s", str(path))
    cfg.rehydrate_max_chars = len(expected)
    append_turn(path, "unmapped reply")
    engine.note_precompact(store, cfg, "s", str(path), "auto")
    assert engine.restore_after_compact(store, cfg, "s", str(path)) == expected
    assert "unmapped reply" in store.p(engine.RESTORE_FILE).read_text()

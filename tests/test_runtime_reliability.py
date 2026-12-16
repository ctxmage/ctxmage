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

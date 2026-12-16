"""Recovery is triggered by a different session without resuming the original."""
import json
from pathlib import Path

import pytest

from ctxmage import cli, codex_setup, engine, hooks
from ctxmage.config import Config
from ctxmage.store import Store


def prompt(path, answer=True):
    rows = [{"type": "user", "uuid": "u", "message": {"content": "Remember the last task"}}]
    if answer:
        rows.append({"type": "assistant", "uuid": "a", "message": {"content": "Completed"}})
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def recover(store):
    hooks.HANDLERS["Recover"]({"session_id": "new", "source": "startup"}, store, Config())


def queued(store, path):
    prompt(path, answer=False)
    with store.lock(store.session_file("old", "build.lock")):
        result = engine.build(store, Config(), "old", str(path), "Finished offline", lock_timeout=0)
        assert result["skipped"] == "build_in_progress"


def test_recover_queued_reply_in_another_session(tmp_path):
    store = Store(tmp_path)
    queued(store, tmp_path / "old.jsonl")
    store.write_json("last_session.json", {"session_id": "new"})
    recover(Store(tmp_path))
    recover(store)
    rows = store.read_jsonl(engine.SEGMENTS)
    assert len(rows) == 1 and "Finished offline" in rows[0]["text"]
    assert store.read_json("last_session.json") == {"session_id": "new"}


def test_recovery_skips_active_owner_and_other_projects(tmp_path):
    store = Store(tmp_path)
    queued(store, tmp_path / "old.jsonl")
    pending = store.p(store.session_file("old", "pending"))
    with store.lock(store.session_file("old", "build.lock")):
        recover(store)
    assert len(list(pending.glob("*.json"))) == 1
    other = Store(tmp_path / "other")
    recover(other)
    assert not store.read_jsonl(engine.SEGMENTS) and not other.read_jsonl(engine.SEGMENTS)
    recover(store)
    assert len(store.read_jsonl(engine.SEGMENTS)) == 1


def test_recover_interrupted_provider_without_resubmission(tmp_path, monkeypatch):
    class Interrupted:
        calls = 0
        def build(self, *args):
            self.calls += 1
            raise KeyboardInterrupt()
    path, store = tmp_path / "log", Store(tmp_path)
    prompt(path)
    provider = Interrupted()
    monkeypatch.setattr(engine, "builder_for", lambda cfg: (provider, ""))
    with pytest.raises(KeyboardInterrupt):
        engine.build(store, Config(), "old", str(path))
    recover(store)
    assert provider.calls == 1
    assert len(store.read_jsonl(engine.SEGMENTS)) == 1
    assert not store.p(store.session_file("old", "build.json")).exists()


def test_missing_transcript_is_retryable_and_reported(tmp_path, capsys):
    store, path = Store(tmp_path), tmp_path / "old.jsonl"
    queued(store, path)
    path.unlink()
    recover(store)
    cli.main(["--project", str(tmp_path), "doctor"])
    assert "Recover" in capsys.readouterr().out
    prompt(path, answer=False)
    recover(store)
    assert "Finished offline" in store.read_jsonl(engine.SEGMENTS)[0]["text"]
    cli.main(["--project", str(tmp_path), "doctor"])
    assert "No unresolved" in capsys.readouterr().out


def test_recovery_registration_is_async_for_both_clients(tmp_path):
    path = tmp_path / "hooks.json"
    codex_setup.write_hooks(path, None)
    for manifest in (path, Path(__file__).parents[1] / "hooks/hooks.json"):
        groups = json.loads(manifest.read_text())["hooks"]["SessionStart"]
        assert any("startup" in group.get("matcher", "") and "Recover" in hook["command"]
                   and hook.get("async") for group in groups for hook in group["hooks"])


def test_recovery_does_not_recreate_deleted_map(tmp_path):
    import shutil
    store = Store(tmp_path)
    queued(store, tmp_path / "old.jsonl")
    shutil.rmtree(store.dir)
    recover(store)
    assert not store.dir.exists()


def test_abrupt_exit_recovered_by_startup_command(tmp_path):
    import os
    import subprocess
    import sys

    transcript = tmp_path / "old.jsonl"
    prompt(transcript)
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    child = '''
import os
from ctxmage import engine
from ctxmage.config import Config
from ctxmage.store import Store

class Terminated:
    def build(self, turn, cmap):
        os._exit(23)

engine.build(Store("."), Config(), "old", "old.jsonl", builder=Terminated())
'''
    result = subprocess.run([sys.executable, "-c", child], env=env, cwd=tmp_path, timeout=10)
    assert result.returncode == 23
    store = Store(tmp_path)
    store.write_json("last_session.json", {"session_id": "new"})
    for agent in ("codex", "claude"):
        subprocess.run([sys.executable, "-m", "ctxmage.hooks", "Recover", agent],
                       input=json.dumps({"session_id": "new", "cwd": str(tmp_path), "source": "startup"}),
                       env=env, cwd=tmp_path, text=True, check=True, timeout=10)
    assert len(store.read_jsonl(engine.SEGMENTS)) == 1
    assert store.read_json("last_session.json") == {"session_id": "new"}


def test_session_end_flushes_pending_locally_below_threshold(tmp_path, monkeypatch):
    store, path = Store(tmp_path), tmp_path / "old.jsonl"
    queued(store, path)
    monkeypatch.setattr(engine, "builder_for", lambda cfg: pytest.fail("unexpected provider"))
    hooks.on_session_end({"session_id": "old", "transcript_path": str(path)}, store, Config())
    assert "Finished offline" in store.read_jsonl(engine.SEGMENTS)[0]["text"]


def test_unavailable_private_state_does_not_block_build(tmp_path, monkeypatch):
    store, path = Store(tmp_path), tmp_path / "log"
    prompt(path)
    with monkeypatch.context() as patch:
        patch.setattr(engine.recovery, "state_dir", lambda: path)  # file, not a directory
        engine.build(store, Config(), "old", str(path))
    assert len(store.read_jsonl(engine.SEGMENTS)) == 1
    health = store.session_file("old", "health.json")
    assert store.read_json(health)["Recover"]["failures"] == 1
    engine.build(store, Config(), "old", str(path))
    assert not store.read_json(health)

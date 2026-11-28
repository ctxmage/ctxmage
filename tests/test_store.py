"""Project state and settings share the agent-independent .ctxmage directory."""
from ctxmage import engine
from ctxmage.store import ROOT_ID, Store


def test_project_state_roundtrip(tmp_path):
    store = Store(tmp_path)
    assert not list(tmp_path.iterdir())
    with store.lock():
        context = store.load_map()
        context.nodes[ROOT_ID].topic = "Shared project"
        store.save_map(context)
        store.write_json("cursors.json", {"session": {"offset": 42}})
    reopened = Store(tmp_path)
    assert reopened.load_map().nodes[ROOT_ID].topic == "Shared project"
    assert reopened.read_json("cursors.json")["session"]["offset"] == 42
    assert {p.name for p in tmp_path.iterdir()} == {".ctxmage"}
    assert (store.dir / ".gitignore").read_text() == "*\n"


def test_project_settings_and_env_precedence(tmp_path, monkeypatch):
    state = tmp_path / ".ctxmage"
    state.mkdir()
    (state / "config.toml").write_text("rehydrate_budget = 1200\nnudge_threshold = 50000\n")
    env_file = tmp_path / "settings.env"
    env_file.write_text("CTXMAGE_REHYDRATE_BUDGET=1600\nCTXMAGE_NUDGE_THRESHOLD=70000\n")
    monkeypatch.setenv("CTXMAGE_ENV_FILE", str(env_file))
    monkeypatch.setenv("CTXMAGE_NUDGE_THRESHOLD", "80000")
    # load_env_file sets missing variables; monkeypatch also restores that key.
    monkeypatch.setenv("CTXMAGE_REHYDRATE_BUDGET", "unused")
    monkeypatch.delenv("CTXMAGE_REHYDRATE_BUDGET")
    store, cfg = engine.open_store(str(tmp_path))
    assert store.dir == state
    assert cfg.rehydrate_budget == 1600
    assert cfg.nudge_threshold == 80000

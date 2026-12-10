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


def test_addon_defaults_sit_between_built_in_and_project_settings(tmp_path, monkeypatch):
    import importlib.metadata as md
    from ctxmage import config

    class EP:
        def __init__(self, name, value):
            self.name, self._v = name, value

        def load(self):
            if isinstance(self._v, Exception):
                raise self._v
            return self._v

    eps = [EP("pro", {"nudge_threshold": 60000, "build_min_tokens": 30000, "not_a_setting": 1}),
           EP("broken", ImportError("gone"))]
    monkeypatch.setattr(md, "entry_points", lambda group: eps if group == config.DEFAULTS_GROUP else [])
    for k in ("NUDGE_THRESHOLD", "BUILD_MIN_TOKENS"):
        monkeypatch.delenv(f"CTXMAGE_{k}", raising=False)
    (tmp_path / "config.toml").write_text("build_min_tokens = 0\n")
    cfg = config.load_config(tmp_path)
    assert cfg.nudge_threshold == 60000           # add-on beats the built-in default
    assert cfg.build_min_tokens == 0              # the project file beats the add-on
    assert cfg.restore_file_budget == config.Config().restore_file_budget
    assert "not_a_setting" not in cfg.extra

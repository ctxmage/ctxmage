"""Compaction must preserve configuration and handle large session records."""
import json
import tomllib
from concurrent.futures import ThreadPoolExecutor

import pytest

from ctxmage import claude_fit, claude_setup, codex_fit, codex_setup, engine
from ctxmage.store import Store


@pytest.fixture(autouse=True)
def defaults(monkeypatch):
    for key in (*claude_setup.WINDOW_ENV, "CTXMAGE_COMPACT_WINDOW", "CLAUDE_CODE_DISABLE_1M_CONTEXT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("ctxmage.config.addon_defaults", lambda: {})


@pytest.mark.parametrize("original", [
    'developer_instructions = """\n[Notes]\nhello\n"""\n',
    'items = [\n [1,2],\n [3,4]\n]\n',
    'developer_instructions = """\nmodel_auto_compact_token_limit = 200000  # set by ctxmage setup\n"""\n',
])
def test_preserve_toml(tmp_path, monkeypatch, original):
    path = tmp_path / "config.toml"
    path.write_text(original)
    monkeypatch.setenv("CTXMAGE_CODEX_GROWTH_LIMIT", "1")
    monkeypatch.setattr(codex_setup, "supports_body_scope", lambda: True)
    codex_setup.write_compact_limit(path)
    data = tomllib.loads(path.read_text())
    for key, value in tomllib.loads(original).items():
        assert data[key] == value
    codex_setup.write_compact_limit(path, remove=True)
    assert path.read_text() == original


def test_shared_client_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("CTXMAGE_CODEX_GROWTH_LIMIT", raising=False)
    monkeypatch.setattr(codex_setup, "supports_body_scope", lambda: True)
    path = tmp_path / "config.toml"
    path.write_text('model_auto_compact_token_limit = 130000  # set by ctxmage setup (130000)\n'
                    'model_auto_compact_token_limit_scope = "body_after_prefix"  # set by ctxmage setup\n')
    codex_setup.write_compact_limit(path)
    assert tomllib.loads(path.read_text()) == {}


def transcript(path, prompt, tokens):
    path.write_text(json.dumps({"type": "user", "message": {"content": prompt}}) + "\n" +
                    json.dumps({"type": "assistant", "uuid": "a", "message": {
                        "model": "claude-opus-5-5", "usage": {"input_tokens": tokens}}}) + "\n")


def test_large_first_record(tmp_path):
    path = tmp_path / "session.jsonl"
    transcript(path, "x" * 2_100_000, 275_000)
    assert engine.session_base(Store(tmp_path), "a", str(path)) == 275_000


def test_paste_does_not_raise_global_window(tmp_path):
    settings = claude_setup._claude_home() / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps(claude_setup._configured({})))
    path = tmp_path / "projects" / "p" / "session.jsonl"
    path.parent.mkdir(parents=True)
    transcript(path, "x" * 1_200_000, 370_000)
    claude_fit.check_session(Store(tmp_path), "a", str(path))
    assert json.loads(settings.read_text())["autoCompactWindow"] == 200_000
    assert claude_fit.recent_fixed(tmp_path / "projects") == 0


def test_large_codex_boundary(tmp_path):
    store = Store(tmp_path)
    path = tmp_path / "rollout.jsonl"
    path.touch()
    inp = {"trigger": "auto", "session_id": "s", "transcript_path": str(path)}
    for i in range(2):
        codex_fit.observe(store, inp, before=275_000)
        with path.open("a") as f:
            f.write(json.dumps({"type": "compacted", "payload": {"message": "x" * 2_100_000}}) + "\n")
            f.write(json.dumps({"type": "token_usage_record", "payload": {
                "response_id": str(i), "usage": {"input_tokens": 270_000}}}) + "\n")
    assert "two automatic" in codex_fit.observe(store, inp)


def test_concurrent_claude_sessions_then_expiry(monkeypatch):
    settings = claude_setup._claude_home() / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps(claude_setup._configured({"theme": "dark"})))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(claude_fit.fit_window, [70_000, 275_000, 90_000, 140_000], "abcd"))
    assert json.loads(settings.read_text())["autoCompactWindow"] == 450_000
    assert len(claude_setup.setup_state()[claude_fit.HISTORY]) == 4
    later = claude_fit.time.time() + claude_fit.MAX_AGE + 1
    monkeypatch.setattr(claude_fit.time, "time", lambda: later)
    claude_fit.fit_window(30_000, "next")
    data = json.loads(settings.read_text())
    assert data["autoCompactWindow"] == 200_000
    assert data["theme"] == "dark"


def test_stale_snapshot_and_interrupted_replace_preserve_settings(tmp_path, monkeypatch):
    from ctxmage import settings_io
    file = tmp_path / "settings.json"
    file.write_bytes(b'{"theme":"dark"}')
    with pytest.raises(RuntimeError):
        settings_io.replace(file, b"{}", b'{"theme":"light"}')

    def fail(*args):
        raise OSError("interrupted")
    monkeypatch.setattr(settings_io.os, "replace", fail)
    with pytest.raises(OSError):
        settings_io.replace(file, b"{}", file.read_bytes())
    assert file.read_bytes() == b'{"theme":"dark"}'
    assert list(tmp_path.iterdir()) == [file]


def test_large_metadata_and_trailing_tool_output(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "200000")
    path = tmp_path / "session.jsonl"
    transcript(path, "hello", 275_000)
    metadata = json.dumps({"type": "system", "data": "x" * 2_100_000}) + "\n"
    path.write_text(metadata + path.read_text() + metadata)
    inp = {"trigger": "auto", "session_id": "s", "transcript_path": str(path)}
    assert claude_fit.pre_compact(Store(tmp_path), inp)


def test_large_paste_allows_one_cut_then_uses_actual_remaining_input(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "200000")
    path = tmp_path / "session.jsonl"
    transcript(path, "x" * 300_000, 370_000)
    inp = {"trigger": "auto", "session_id": "s", "transcript_path": str(path)}
    store = Store(tmp_path)
    assert not claude_fit.pre_compact(store, inp)
    with path.open("a") as f:
        f.write('{"type":"system","subtype":"compact_boundary"}\n')
        f.write(json.dumps({"type": "assistant", "uuid": "b", "message": {
            "model": "claude-opus-5-5", "usage": {"input_tokens": 275_000}}}) + "\n")
    assert claude_fit.pre_compact(store, inp)
    assert not claude_setup.setup_state()


def test_codex_delayed_usage_across_prompts(tmp_path):
    store = Store(tmp_path)
    path = tmp_path / "rollout.jsonl"
    path.touch()
    inp = {"trigger": "auto", "session_id": "s", "transcript_path": str(path)}
    for i in range(2):
        codex_fit.observe(store, inp, before=275_000)
        with path.open("a") as f:
            f.write('{"type":"compacted"}\n{"type":"token_usage_record",')
        assert codex_fit.observe(store, inp) is None
        with path.open("a") as f:
            f.write('"payload":{"response_id":"r","usage":{"input_tokens":270000}}}\n')
    assert "two automatic" in codex_fit.observe(store, inp)


def test_setup_discards_legacy_peak_without_overwriting_user_choices(monkeypatch):
    monkeypatch.setenv("CTXMAGE_COMPACT_WINDOW", "225000")
    claude_setup.save_setup_state({"claude_autoCompactWindow": 550_000,
                                   "claude_fixed_tokens": 370_000})
    assert claude_setup._configured({"autoCompactWindow": 600_000})["autoCompactWindow"] == 600_000
    assert claude_setup._configured({"autoCompactWindow": 550_000})["autoCompactWindow"] == 225_000
    state = claude_setup.setup_state()
    assert "claude_fixed_tokens" not in state
    assert state[claude_fit.FLOOR] == 225_000


def test_default_migration_is_reversible_and_dry_run_is_read_only(tmp_path, monkeypatch):
    monkeypatch.delenv("CTXMAGE_CODEX_GROWTH_LIMIT", raising=False)
    path = tmp_path / "config.toml"
    original = b'\xef\xbb\xbfmodel = "custom"\r\n[profiles.work]\r\nmodel = "another"\r\n'
    legacy = original.replace(b"[profiles.work]", b"model_auto_compact_token_limit = 200000  # set by ctxmage setup\r\n[profiles.work]")
    path.write_bytes(legacy)
    assert codex_setup.write_compact_limit(path, dry_run=True) == "native"
    assert path.read_bytes() == legacy
    assert codex_setup.write_compact_limit(path) == "native"
    assert path.read_bytes() == original
    monkeypatch.setenv("CTXMAGE_CODEX_GROWTH_LIMIT", "1")
    monkeypatch.setattr(codex_setup, "supports_body_scope", lambda: True)
    assert codex_setup.write_compact_limit(path) == "set"
    assert codex_setup.write_compact_limit(path, remove=True) == "removed"
    assert path.read_bytes() == original


def test_codex_opt_in_survives_update_and_cli_absence(tmp_path, monkeypatch):
    from ctxmage import updater
    path = tmp_path / "config.toml"
    monkeypatch.setenv("CTXMAGE_CODEX_GROWTH_LIMIT", "1")
    monkeypatch.setenv("CTXMAGE_COMPACT_WINDOW", "164000")
    monkeypatch.setattr(codex_setup, "supports_body_scope", lambda: True)
    assert codex_setup.write_compact_limit(path) == "set"
    original = path.read_bytes()
    monkeypatch.delenv("CTXMAGE_CODEX_GROWTH_LIMIT")
    monkeypatch.delenv("CTXMAGE_COMPACT_WINDOW")
    assert "CTXMAGE_CODEX_GROWTH_LIMIT" not in updater._env({})
    assert codex_setup.write_compact_limit(path) == "set"
    assert path.read_bytes() == original
    monkeypatch.setattr(codex_setup, "supports_body_scope", lambda: False)
    assert codex_setup.write_compact_limit(path) == "unsupported"
    monkeypatch.setattr(codex_setup, "supports_body_scope", lambda: True)
    assert codex_setup.write_compact_limit(path) == "set"
    assert path.read_bytes() == original
    monkeypatch.setenv("CTXMAGE_CODEX_GROWTH_LIMIT", "0")
    codex_setup.write_compact_limit(path)
    monkeypatch.delenv("CTXMAGE_CODEX_GROWTH_LIMIT")
    assert codex_setup.write_compact_limit(path) == "native"
    assert not path.read_bytes()


def test_observed_summary_counted_once():
    args = (167_000, 120_000, 167_000, "claude-opus-5-5")
    assert claude_fit.futile(*args)
    assert not claude_fit.futile(*args, observed=True)


def test_no_lock_on_repeat_and_notify_lowering(tmp_path, monkeypatch):
    from unittest.mock import Mock
    settings = claude_setup._claude_home() / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps(claude_setup._configured({})))
    claude_fit.fit_window(275_000, "large")
    with monkeypatch.context() as patch:
        patch.setattr(claude_fit, "settings_lock", Mock(side_effect=AssertionError))
        assert claude_fit.fit_window(275_000, "large") is None
    later = claude_fit.time.time() + claude_fit.MAX_AGE + 1
    monkeypatch.setattr(claude_fit.time, "time", lambda: later)
    path = tmp_path / "next.jsonl"
    transcript(path, "hi", 30_000)
    store = Store(tmp_path)
    claude_fit.check_session(store, "next", str(path))
    assert "lowered from 450K to 200K" in claude_fit.take_note(store, "next")

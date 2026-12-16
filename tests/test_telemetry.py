"""Usage reports: they match telemetry/schema.json, carry nothing from the work, honour every off
switch, wait for the notice, and go out at most once a day."""
import json
import time
from pathlib import Path

import pytest

from ctxmage import engine, telemetry as T
from ctxmage.config import Config
from ctxmage.store import ContextMap, Store

SCHEMA = json.loads((Path(__file__).parents[1] / "telemetry" / "schema.json").read_text())
SECRET = "stripe-webhook-idempotency"   # appears in the project's prompts, path and map


def _user(uuid, text):
    return {"type": "user", "uuid": uuid, "message": {"role": "user", "content": text}}


def _asst(uuid, mid, ctx, ts=""):
    return {"type": "assistant", "uuid": uuid, "timestamp": ts,
            "message": {"id": mid, "model": "claude-opus-5-5", "content": [{"type": "text", "text": "ok"}],
                        "usage": {"input_tokens": 1, "cache_read_input_tokens": ctx,
                                  "cache_creation_input_tokens": 500, "output_tokens": 100}}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    for v in ("DO_NOT_TRACK", "CTXMAGE_TELEMETRY", *T.CI_VARS):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("CTXMAGE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("CTXMAGE_TELEMETRY_URL", "https://example.invalid/ingest")
    sent = []
    monkeypatch.setattr(T, "post", lambda url, body, timeout=2.0: sent.append((url, body)) or True)
    # The hook starts the send as a detached process; tests run that process's work inline, with
    # the hook's clock.
    monkeypatch.setattr(T, "_spawn", lambda project: T.send_due(str(project), now=_clock[0]))
    real_tick = T.tick
    def tick(store, cfg, sid, transcript, now=None):
        _clock[0] = now or time.time()
        return real_tick(store, cfg, sid, transcript, now=_clock[0])
    monkeypatch.setattr(T, "tick", tick)
    return tmp_path, sent


_clock = [0.0]


def _restored_project(tmp_path):
    """A project with one finished reset + /clear restore and a recall after it."""
    store = Store(tmp_path / SECRET)
    m = ContextMap(f"{SECRET} service")
    m.apply_ops({"add": [{"key": "a", "kind": "task", "topic": f"Fix {SECRET}", "details": SECRET, "parent": "root"},
                         {"key": "b", "kind": "decision", "topic": "Rule: never log card numbers",
                          "details": "never log card numbers", "parent": "root"}]})
    store.save_map(m)
    old = tmp_path / "OLD.jsonl"
    old.write_text("\n".join(json.dumps(e) for e in [_user("u1", f"Fix the {SECRET} bug"),
                                                      _asst("a1", "m1", 90_000)]) + "\n")
    store.write_json("last_session.json", {"session_id": "OLD", "transcript_path": str(old)})
    engine.request_reset(store, Config(), None)
    new = tmp_path / "NEW-session.jsonl"
    engine.consume_pending(store, Config(), "NEW-session", str(new))
    new.write_text("\n".join(json.dumps(_asst(f"b{i}", f"n{i}", 20_000 + i * 1000,
                                              f"2026-11-20T10:{i:02d}:00Z")) for i in range(12)) + "\n")
    store.append_jsonl("ledger.jsonl", {"at": time.time(), "kind": "recall", "query": SECRET, "nodes": 0,
                                        "passages": 0})
    return store, str(new)


def _validate(body):
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(body, SCHEMA)


def test_observed_models_share_one_restore(env):
    tmp_path, sent = env
    store, path = _restored_project(tmp_path)
    rows = [json.loads(line) for line in Path(path).read_text().splitlines()]
    rows[0]["message"]["model"] = "claude-sonnet-5-5"
    rows[1]["message"]["model"] = "claude-sonnet-5-5"
    rows[1]["isSidechain"] = True
    rows[2]["message"]["model"] = SECRET
    del rows[3]["message"]["model"]
    Path(path).write_text("".join(json.dumps(row) + "\n" for row in rows))
    T.mark_notice_shown()
    now = time.time()
    T.tick(store, Config(), "NEW-session", path, now=now)
    T.tick(store, Config(), "NEW-session", path, now=now + 2 * 86400)
    body = sent[0][1]
    _validate(body)
    assert SECRET not in json.dumps(body)
    events = {e["type"]: e for e in body["events"]}
    assert events["checkin"]["setup"]["model_family"] == "unknown"
    restore = events["restore"]
    assert restore["setup"]["model_family"] == "mixed"
    usage = {u["model"]: u for u in restore["model_usage"]}
    assert {k: v["calls"] for k, v in usage.items()} == {
        "claude-sonnet-5-5": 2, "claude-opus-5-5": 8, "unknown": 1, "other": 1}
    assert usage["claude-sonnet-5-5"]["output_tokens"] == 200
    for key in ("tokens_with", "tokens_without", "usd_with", "usd_without"):
        assert sum(u[key] for u in usage.values()) == pytest.approx(restore[key], abs=0.00005)


def test_public_model_prices_and_schema_agree():
    from ctxmage.pricing import PRICING
    usage = SCHEMA["$defs"]["restore"]["properties"]["model_usage"]
    labels = usage["items"]["properties"]["model"]["enum"]
    families = {"fable", "opus", "sonnet", "haiku", "gpt", "gemini", "other", "unknown"}
    assert set(labels) == T.PUBLIC_MODELS | families
    assert usage["maxItems"] == len(labels)
    assert {"gpt-6.3-astra", "claude-fable-5-2"} <= T.PUBLIC_MODELS
    for name in T.PUBLIC_MODELS:
        assert any(PRICING.rates(f"{provider}:{name}") for provider in ("openai", "anthropic", "gemini"))
    assert PRICING.cost("claude-fable-5-2", cache_read=1_000_000) == 0.20
    assert PRICING.cost("openai:gpt-6.3-astra", cache_write=1_000_000) == 10


def test_codex_versions_are_distinct_within_gpt():
    family, usage = T.model_breakdown({
        "openai:gpt-6.2-sol": {"calls": 1, "usd_with": 0, "usd_without": 0},
        "openai:gpt-6.2-astra": {"calls": 2, "usd_with": 0, "usd_without": 0},
    })
    assert family == "gpt"
    assert [u["model"] for u in usage] == ["gpt-6.2-sol", "gpt-6.2-astra"]


@pytest.mark.parametrize("level", ["basic", "detailed"])
def test_report_matches_schema_and_carries_nothing_from_the_work(env, level):
    tmp_path, sent = env
    store, transcript = _restored_project(tmp_path)
    T.mark_notice_shown()
    with T._locked():
        st = T.load_state(); st["level"] = level; T.save_state(st)
    day1 = time.time()
    T.tick(store, Config(), "NEW-session", transcript, now=day1)              # day 1 so far, restore measuring
    T.tick(store, Config(), "NEW-session", transcript, now=day1 + 2 * 86400)  # restore finished, day 1 over
    assert len(sent) == 2
    first, body = sent[0][1], sent[1][1]
    _validate(first)
    _validate(body)
    early = next(e for e in first["events"] if e["type"] == "restore")
    assert early["final"] is False and any(e["type"] == "checkin" for e in first["events"])
    # day 1, now finished, and the current day so far (the server replaces a day on resend)
    kinds = sorted((e["type"], e["day"]) for e in body["events"] if e["type"] != "restore")
    days = [time.strftime("%Y-%m-%d", time.gmtime(t)) for t in (day1, day1 + 2 * 86400)]
    per_day = ["checkin", "project"] if level == "detailed" else ["checkin"]
    assert kinds == sorted((k, d) for k in per_day for d in days)
    assert sum(e["type"] == "restore" for e in body["events"]) == 1
    restore = next(e for e in body["events"] if e["type"] == "restore")
    assert restore["final"] is True and restore["id"] == early["id"]      # the same restore, updated
    assert restore["mode"] == "clear" and restore["calls_after"] == 12 and restore["recalls_after"] == 1
    assert restore["usd_without"] > restore["usd_with"] > 0
    text = json.dumps([first, body])
    for private in (SECRET, "NEW-session", "OLD", str(tmp_path), "card numbers"):
        assert private not in text
    if level == "detailed":
        assert restore["detail"]["picked_by_kind"]["task"] >= 1
        assert restore["detail"]["recalls_empty"] == 1
        assert restore["detail"]["standing_rules_seen"] == 1
    else:
        assert all("detail" not in e for e in body["events"])
    log = (T.state_dir() / "telemetry-sent.jsonl").read_text().splitlines()
    assert json.loads(log[-1])["report"] == body


@pytest.mark.parametrize("var,value", [("DO_NOT_TRACK", "1"), ("CTXMAGE_TELEMETRY", "0"), ("CI", "true"),
                                       ("GITHUB_ACTIONS", "true")])
def test_off_switches_collect_and_send_nothing(env, monkeypatch, var, value):
    tmp_path, sent = env
    store, transcript = _restored_project(tmp_path)
    T.mark_notice_shown()
    monkeypatch.setenv(var, value)
    assert T.tick(store, Config(), "NEW-session", transcript, now=time.time() + 2 * 86400) == "off"
    assert not sent and not (T.state_dir() / "telemetry-activity.json").exists()
    assert T.take_notice() == ""


def test_turned_off_by_command(env):
    tmp_path, sent = env
    store, transcript = _restored_project(tmp_path)
    with T._locked():
        st = T.load_state(); st["enabled"] = False; T.save_state(st)
    assert T.tick(store, Config(), "NEW-session", transcript) == "off" and not sent
    assert "telemetry off" in T.off_reason(T.load_state())


def test_waits_for_the_notice_or_a_week(env):
    tmp_path, sent = env
    store, transcript = _restored_project(tmp_path)
    now = time.time()
    T.tick(store, Config(), "NEW-session", transcript, now=now)
    T.tick(store, Config(), "NEW-session", transcript, now=now + 2 * 86400)
    assert not sent                                      # notice never shown, still in the first week
    T.tick(store, Config(), "NEW-session", transcript, now=now + 8 * 86400)
    assert len(sent) == 1                                # a week passed


def test_take_notice_once(env):
    assert T.take_notice() == T.NOTICE
    assert T.take_notice() == ""
    assert T.load_state()["notice_shown"]


def test_hourly_only_changes_and_a_failed_send_is_kept(env, monkeypatch):
    tmp_path, sent = env
    store, transcript = _restored_project(tmp_path)
    T.mark_notice_shown()
    now = time.time()
    assert T.tick(store, Config(), "NEW-session", transcript, now=now) == "started a send"
    assert len(sent) == 1
    assert T.tick(store, Config(), "NEW-session", transcript, now=now + 600) == "queued"   # within the hour
    assert len(sent) == 1
    T.tick(store, Config(), "NEW-session", transcript, now=now + 3700)    # an hour on, nothing changed
    assert len(sent) == 1
    calls = []
    monkeypatch.setattr(T, "post", lambda url, body, timeout=2.0: calls.append(body) and False)
    T.tick(store, Config(), "NEW-session", transcript, now=now + 2 * 86400)   # day over, restore final: fails
    assert len(calls) == 1
    monkeypatch.setattr(T, "post", lambda url, body, timeout=2.0: sent.append((url, body)) or True)
    T.tick(store, Config(), "NEW-session", transcript, now=now + 2 * 86400 + 3700)
    kinds = [e["type"] for e in sent[-1][1]["events"]]
    assert "restore" in kinds and "checkin" in kinds                       # the failed report went again
    n = len(sent)
    T.tick(store, Config(), "NEW-session", transcript, now=now + 3 * 86400)
    assert all(e["type"] != "restore" for _, b in sent[n:] for e in b["events"])   # final: never again


def test_the_hook_never_waits_for_a_send(env, monkeypatch):
    """The Stop hook starts the send detached and returns; a send holding the lock delays nothing."""
    tmp_path, sent = env
    store, transcript = _restored_project(tmp_path)
    T.mark_notice_shown()
    started = []
    monkeypatch.setattr(T, "_spawn", lambda project: started.append(project))
    with T._locked():                       # as if a background send were running
        t0 = time.monotonic()
        assert T.tick(store, Config(), "NEW-session", transcript) == "started a send"
        assert time.monotonic() - t0 < 0.5
        assert T.send_due(str(store.project)) == "another send is running"
    assert started and not sent


def test_spawn_starts_a_detached_process(monkeypatch):
    seen = {}
    class P:
        def __init__(self, cmd, **kw):
            seen.update(cmd=cmd, **kw)
    monkeypatch.setattr(T.subprocess, "Popen", P)
    T._spawn("/some/project")
    assert seen["cmd"][1:] == ["-m", "ctxmage.telemetry_send", "/some/project"]
    assert seen["stdout"] is T.subprocess.DEVNULL and seen["stderr"] is T.subprocess.DEVNULL
    assert seen.get("start_new_session") or seen.get("creationflags")


def test_endpoint_default_and_override(monkeypatch):
    monkeypatch.delenv("CTXMAGE_TELEMETRY_URL", raising=False)
    assert T.endpoint() == "https://api.brainstorm-map.com/functions/v1/ctxmage-telemetry"
    monkeypatch.setenv("CTXMAGE_TELEMETRY_URL", "https://example.invalid/custom/")
    assert T.endpoint() == "https://example.invalid/custom"
    monkeypatch.setenv("CTXMAGE_TELEMETRY_URL", "")
    assert T.endpoint() == ""


def test_no_endpoint_sends_nothing(env, monkeypatch):
    tmp_path, sent = env
    monkeypatch.delenv("CTXMAGE_TELEMETRY_URL")
    monkeypatch.setattr(T, "ENDPOINT", "")
    store, transcript = _restored_project(tmp_path)
    T.mark_notice_shown()
    now = time.time()
    T.tick(store, Config(), "NEW-session", transcript, now=now)
    T.tick(store, Config(), "NEW-session", transcript, now=now + 2 * 86400)
    assert not sent


def test_show_previews_without_changing_anything(env):
    tmp_path, sent = env
    store, transcript = _restored_project(tmp_path)
    T.tick(store, Config(), "NEW-session", transcript)
    body = T.preview(store, Config(), now=time.time() + 2 * 86400)
    _validate(body)
    assert [e["type"] for e in body["events"]].count("restore") == 1
    again = T.preview(store, Config(), now=time.time() + 2 * 86400)
    assert [e["type"] for e in again["events"]] == [e["type"] for e in body["events"]]   # repeatable
    assert not store.read_json(T.PROJECT_STATE, {}).get("queued")      # nothing marked as queued


def test_reset_id_and_forget(env):
    first = T.load_state()["install_id"]
    T.save_state(T.load_state())
    assert "new install ID" in T.reset_id()
    second = T.load_state()["install_id"]
    assert second != first
    assert "nothing had been sent" in T.forget() and T.load_state()["install_id"] != second


def test_bands_and_descriptors():
    assert T.size_band(0) == "0" and T.size_band(9) == "1-9" and T.size_band(10_001) == "10k+"
    assert T.tokens_band(119_999) == "60-120k" and T.tokens_band(2_000_000) == "1M+"
    assert T.model_family("claude-opus-5-5") == "opus" and T.model_family("o3-mini") == "gpt"
    assert T.model_family("gpt-5.2-codex") == "gpt" and T.model_family("llama") == "other"


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset to switch the local zone")
@pytest.mark.parametrize("zone", ["UTC", "America/New_York", "Europe/London", "Asia/Jerusalem"])
def test_transcript_timestamps_are_read_as_utc_in_every_zone_and_season(monkeypatch, zone):
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        assert T._epoch("2026-07-01T12:00:00.000Z") == 1782907200.0   # summer: daylight saving
        assert T._epoch("2026-01-15T12:00:00Z") == 1768478400.0       # winter
        assert T._epoch("not a timestamp") is None
    finally:
        monkeypatch.undo()
        time.tzset()


def test_send_now_ignores_the_daily_limit_and_reaches_other_projects(env, tmp_path):
    """`ctxmage telemetry send` goes out the same day, even before the notice, and picks up a
    finished restore from a project other than the one it runs in."""
    _, sent = env
    store, transcript = _restored_project(tmp_path)
    now = time.time()
    T.tick(store, Config(), "NEW-session", transcript, now=now)            # activity only, no notice yet
    assert not sent
    other = Store(tmp_path / "elsewhere")
    msg = T.send_now(other, Config(), now=now + 2 * 86400)
    assert msg.startswith("sent a report") and len(sent) == 1
    types = [e["type"] for e in sent[0][1]["events"]]
    assert "restore" in types and "checkin" in types
    assert SECRET not in json.dumps(sent[0][1])
    assert T.send_now(other, Config(), now=now + 2 * 86400 + 60).startswith("nothing to send")
    assert len(sent) == 1


def test_send_now_keeps_the_report_when_the_server_is_down(env, tmp_path, monkeypatch):
    _, sent = env
    store, transcript = _restored_project(tmp_path)
    now = time.time()
    T.tick(store, Config(), "NEW-session", transcript, now=now)
    monkeypatch.setattr(T, "post", lambda url, body, timeout=2.0: False)
    assert T.send_now(store, Config(), now=now + 2 * 86400).startswith("the server could not be reached")
    monkeypatch.setattr(T, "post", lambda url, body, timeout=2.0: sent.append((url, body)) or True)
    assert T.send_now(store, Config(), now=now + 2 * 86400 + 60).startswith("sent a report")
    assert any(e["type"] == "restore" for e in sent[0][1]["events"])


def test_send_now_honours_the_off_switch(env, tmp_path, monkeypatch):
    _, sent = env
    store, _ = _restored_project(tmp_path)
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    assert "off" in T.send_now(store, Config()) and not sent


def test_daily_send_reports_restores_from_a_project_never_revisited(env, tmp_path):
    """A finished restore is sent by the daily report from another project: the user doesn't
    have to come back to the project it happened in."""
    _, sent = env
    store, transcript = _restored_project(tmp_path)
    T.mark_notice_shown()
    now = time.time()
    T.tick(store, Config(), "NEW-session", transcript, now=now)            # last turn in the project
    sent.clear()
    other = Store(tmp_path / "elsewhere")
    T.tick(other, Config(), "OTHER", "", now=now + 2 * 86400)
    restores = [e for e in sent[0][1]["events"] if e["type"] == "restore"]
    assert len(restores) == 1 and restores[0]["calls_after"] == 12 and restores[0]["final"]
    T.tick(other, Config(), "OTHER", "", now=now + 3 * 86400)              # never sent twice
    assert all(e["type"] != "restore" for body in sent[1:] for e in body[1]["events"])


def test_show_previews_restores_from_other_projects(env, tmp_path):
    _, sent = env
    store, transcript = _restored_project(tmp_path)
    now = time.time()
    T.tick(store, Config(), "NEW-session", transcript, now=now)
    for _ in range(2):                                                     # previewing queues nothing
        body = T.preview(Store(tmp_path / "elsewhere"), Config(), now=now + 2 * 86400)
        assert sum(e["type"] == "restore" for e in body["events"]) == 1
    assert not sent

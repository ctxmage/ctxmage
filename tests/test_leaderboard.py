import json
import os
import time
import uuid

import pytest

from ctxmage import cli, leaderboard as board, telemetry as T
from ctxmage.config import Config


@pytest.fixture
def calls(monkeypatch):
    for name in (*T.CI_VARS, "DO_NOT_TRACK", "CTXMAGE_TELEMETRY", "CTXMAGE_TELEMETRY_URL"):
        monkeypatch.delenv(name, raising=False)
    calls = []

    def request(action, profile, releases=None, timeout=5):
        calls.append((action, profile["installation"], releases))
        return {"alias": "Mage 012345abcdef"} if action == "publish" else {"withdrawn": True}

    monkeypatch.setattr(board, "_request", request)
    monkeypatch.setattr(T, "post", lambda *args, **kwargs: True)
    return calls


def restore(days=0):
    return {"type": "restore", "id": str(uuid.uuid4()), "day": T.day_of(time.time()-days*86400)}


def send(events):
    with T._locked():
        state = T.load_state()
        T.save_state(state)
        assert T._send(state, Config(), events, time.time())[0]
        return state["install_id"]


def command(*args):
    return cli.main(["leaderboard", *args])


def test_join_requires_consent_and_limits_history(calls, capsys):
    send([restore()])
    T.reset_id()
    event = restore()
    owner = send([event, restore(95), {"type": "checkin"}])
    assert command("join") != 0
    assert command("sync") != 0
    assert not calls
    assert command("join", "--confirm-public") == 0
    assert calls == [("publish", owner, [event["id"]])]
    profile = T.state_dir() / board.FILE
    if os.name != "nt":
        assert profile.stat().st_mode & 0o077 == 0
    secret = json.loads(profile.read_text())["secret"]
    assert secret not in capsys.readouterr().out
    assert secret not in (T.state_dir() / "telemetry-sent.jsonl").read_text()
    future = restore()
    send([future])
    assert calls[-1] == ("publish", owner, [future["id"]])
    assert command("leave") == 0
    assert not profile.exists()
    send([restore()])
    assert calls[-1] == ("leave", owner, None)


def test_new_user_can_join_before_first_report_and_reset_breaks_link(calls):
    assert command("join", "--confirm-public") == 0
    assert not calls
    old = send([restore()])
    assert len(calls) == 1
    T.reset_id()
    send([restore()])
    assert command("sync") != 0
    assert len(calls) == 1
    assert command("leave") == 0
    assert calls[-1] == ("leave", old, None)


@pytest.mark.parametrize("var", ["DO_NOT_TRACK", "CTXMAGE_TELEMETRY_URL"])
def test_respect_opt_out_and_custom_endpoint(calls, monkeypatch, var):
    monkeypatch.setenv(var, "1")
    assert command("join", "--confirm-public") != 0
    assert not calls


def test_failed_leave_stops_future_publication_and_keeps_key_for_retry(calls, monkeypatch):
    assert command("join", "--confirm-public") == 0
    send([restore()])
    def fail(*args, **kwargs):
        raise TimeoutError
    with monkeypatch.context() as patch:
        patch.setattr(board, "_request", fail)
        send([restore()])
        assert command("leave") != 0
    send([restore()])
    assert len(calls) == 1
    assert command("leave") == 0
    assert calls[-1][0] == "leave"


def test_publish_request_never_contains_report_data(monkeypatch):
    from io import BytesIO

    class Opener:
        def open(self, request, timeout):
            assert request.full_url == board.URL + "publish"
            assert request.get_header("Content-type") == "application/json"
            assert json.loads(request.data) == {
                "secret": "f"*64, "installation": "local", "consent": "public-v1", "releases": ["id"]
            }
            return BytesIO(b'{"alias":"Mage 012345abcdef"}')

    monkeypatch.setattr(board.urllib.request, "build_opener", lambda handler: Opener())
    assert board._request("publish", {"installation": "local", "secret": "f"*64, "other": "private"},
                          ["id"]) == {"alias": "Mage 012345abcdef"}


def test_forget_clears_current_membership_and_stops_updates(calls):
    assert command("join", "--confirm-public") == 0
    send([restore()])
    state = T.load_state()
    state["last_send"] = T.day_of(time.time())
    T.save_state(state)
    T.forget()
    assert not (T.state_dir() / board.FILE).exists()
    send([restore()])
    assert len(calls) == 1

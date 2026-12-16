"""Opt-in release of specific, previously sent restores for public leaderboard scores."""
from __future__ import annotations

from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import time
import urllib.request

from . import telemetry as T

URL = "https://api.brainstorm-map.com/functions/v1/ctxmage-leaderboard/v1/"
FILE = "leaderboard.json"
DISCLOSURE = (
    "Joining publishes your generated alias and rounded savings for the last 90 days and future "
    "reports, filterable by agent, model family, billing and period. People may infer usage from "
    "these filters. Run ctxmage leaderboard join --confirm-public to opt in."
)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _save(profile):
    directory = T.state_dir()
    # Create privately before any network request, even if the response is lost.
    f = tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False)
    try:
        with f:
            json.dump(profile, f)
        os.replace(f.name, directory / FILE)
    finally:
        Path(f.name).unlink(missing_ok=True)


def _request(action, profile, releases=None, timeout=5):
    body = {"installation": profile["installation"], "secret": profile["secret"]}
    if action == "publish":
        body.update(consent="public-v1", releases=releases)
    req = urllib.request.Request(URL + action, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=timeout) as response:
        return json.loads(response.read(1024))


def _publish(profile, ids, timeout):
    try:
        alias = _request("publish", profile, ids, timeout).get("alias")
        if not isinstance(alias, str) or not re.fullmatch(r"Mage [0-9a-f]{12}", alias):
            raise ValueError()
        profile["alias"] = alias
    except (OSError, ValueError, AttributeError, HTTPException):
        profile["failed"] = True
        _save(profile)
        return False
    _save(profile)
    return True


def _ids(report, first_day):
    return [e["id"] for e in report["events"] if e.get("type") == "restore" and e["day"] >= first_day]


def after_report(report, remaining):
    """Run under the telemetry lock, only for an opted-in, successful standard send."""
    profile = T._read(FILE, {})
    if (not profile.get("active") or profile.get("installation") != report["install_id"]
            or T.endpoint() != T.ENDPOINT):
        return
    ids = _ids(report, T.day_of(time.time() - 90 * 86400))
    if ids:
        if remaining < 0.1:
            profile["failed"] = True
            _save(profile)
        else:
            _publish(profile, ids, remaining)


def _history(installation):
    ids = {}
    start = T.day_of(time.time() - 90 * 86400)
    path = T.state_dir() / "telemetry-sent.jsonl"
    if path.is_file():
        with path.open(encoding="utf-8") as log:
            for line in log:
                try:
                    report = json.loads(line)["report"]
                    if report["install_id"] == installation:
                        ids.update(dict.fromkeys(_ids(report, start)))
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
    return list(ids)


def run(action, confirm_public=False):
    if action == "join" and not confirm_public:
        print(DISCLOSURE)
        return 2
    with T._locked():
        state = T.load_state()
        profile = T._read(FILE, {})
        if action == "status":
            if not profile:
                print("Leaderboard participation is off.")
            elif not profile.get("active"):
                print("Withdrawal pending. Retry ctxmage leaderboard leave.")
            else:
                print("Public leaderboard:", profile.get("alias", "waiting for a reported restore"))
                if profile.get("failed"):
                    print("Some scores may be missing. Run ctxmage leaderboard sync.")
                if T.off_reason(state) or T.endpoint() != T.ENDPOINT or state["install_id"] != profile["installation"]:
                    print("Automatic updates paused. Use ctxmage leaderboard leave to withdraw.")
            return 0
        if action == "leave":
            if profile:
                profile["active"] = False
                _save(profile)
                try:
                    if _request("leave", profile).get("withdrawn") is not True:
                        raise ValueError()
                except (OSError, ValueError, AttributeError, HTTPException):
                    print("Updates stopped locally. Withdrawal unconfirmed. Retry ctxmage leaderboard leave.")
                    return 1
                (T.state_dir() / FILE).unlink()
            print("Participation is off. Cached scores may remain visible for up to a minute.")
            return 0
        if T.off_reason(state) or T.endpoint() != T.ENDPOINT:
            print("Public scores require enabled reports to the standard ctxmage endpoint.")
            return 1
        if profile and (profile["installation"] != state["install_id"] or not profile.get("active")):
            print("Run ctxmage leaderboard leave before joining with this installation.")
            return 1
        if not profile:
            if action != "join":
                print("Participation is off.")
                return 1
            T.save_state(state)
            profile = {"secret": secrets.token_hex(32), "installation": state["install_id"], "active": True}
            _save(profile)
        ids = _history(state["install_id"])
        for i in range(0, len(ids), T.MAX_EVENTS):
            if not _publish(profile, ids[i:i + T.MAX_EVENTS], 5):
                print("Publication unconfirmed. Retry ctxmage leaderboard sync or withdraw with ctxmage leaderboard leave.")
                return 1
        if profile.pop("failed", None):
            _save(profile)
        print("Opted in:", profile.get("alias", "waiting for a reported restore"))
        print("Scores update daily after five matching restores and 100,000 baseline tokens.")
        return 0

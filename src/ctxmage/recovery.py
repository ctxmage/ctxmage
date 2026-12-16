"""Track unfinished builds privately, scoped to a project across agent sessions."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

from . import health
from .telemetry import state_dir


def _directory(store):
    project = os.path.normcase(str(store.project.resolve()))
    return state_dir() / "recovery" / hashlib.sha256(os.fsencode(project)).hexdigest()


def marker(store, sid):
    return _directory(store) / (hashlib.sha256(sid.encode()).hexdigest() + ".json")


def remember(store, sid, transcript):
    """Only trust transcript paths supplied by the original hook or build command.
    Never let a project's pending files nominate an arbitrary file for replay.
    """
    try:
        _write(marker(store, sid), sid, transcript)
    except OSError as exc:
        health.record(store, sid, "Recover", type(exc).__name__)
        return False
    return True


def finish(store, sid):
    try:
        marker(store, sid).unlink(missing_ok=True)
    except OSError as exc:
        health.record(store, sid, "Recover", type(exc).__name__)
    else:
        health.record(store, sid, "Recover")


def _write(path, sid, transcript):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    f = tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8")
    try:
        with f:
            json.dump({"session": sid, "transcript": str(Path(transcript).resolve())}, f)
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def run(store, cfg):
    """Best-effort startup pass. One bad or busy session must not block the rest."""
    from .engine import build
    for path in _directory(store).glob("*.json"):
        sid = None
        try:
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue  # owner finished after the directory scan
            sid = item["session"]
            if marker(store, sid) != path:
                raise ValueError("Invalid recovery record")
            # The user may have intentionally removed the map or the session.
            # Checking before opening the lock avoids recreating that state.
            if not store.p(store.session_file(sid, "build.lock")).is_file():
                path.unlink(missing_ok=True)
                continue
            result = build(store, cfg, sid, item["transcript"], record_session=False,
                           lock_timeout=0, recovering=True)
            if not result.get("skipped"):
                store.append_jsonl("hook.log", {"at": time.time(), "event": "Recover", **result})
        except Exception as exc:
            if isinstance(sid, str):
                health.record(store, sid, "Recover", type(exc).__name__)
            store.append_jsonl("errors.log", {"at": time.time(), "event": "Recover",
                                              "error": type(exc).__name__})

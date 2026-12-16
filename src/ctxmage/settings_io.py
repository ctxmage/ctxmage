"""Serialize ctxmage settings edits and reject stale snapshots from external editors."""
import json
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .store import _lock_file, _unlock_file


@contextmanager
def settings_lock():
    from .telemetry import state_dir
    root = state_dir()
    root.mkdir(parents=True, exist_ok=True)
    with (root / "settings.lock").open("a+b") as f:
        _lock_file(f)
        try:
            yield
        finally:
            _unlock_file(f)


def snapshot(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def replace(path: Path, content: bytes, expected: bytes | None):
    """Keep symlinks and existing permissions. Never truncate the original."""
    target = path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    f = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
    tmp = Path(f.name)
    try:
        with f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        if expected is not None:
            tmp.chmod(stat.S_IMODE(target.stat().st_mode))
        if snapshot(target) != expected:
            raise RuntimeError(f"{path} changed during setup. Retry to keep the latest edits.")
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def write_json(path, data, expected):
    replace(path, (json.dumps(data, indent=2) + "\n").encode(), expected)

"""Describe what `setup --dry-run` would change in a JSON settings file, one line per change."""

from __future__ import annotations

import json
from pathlib import Path


def _show(v) -> str:
    return json.dumps(v, ensure_ascii=False)


def describe(path: Path, before, after, key: str = "") -> list[str]:
    """Lines like `settings.json: set env.X = "5000"`, `... add to permissions.allow: "Bash(...)"`."""
    where = f"{path}: "
    if isinstance(before, dict) and isinstance(after, dict):
        out = []
        for k in list(before) + [k for k in after if k not in before]:
            sub = f"{key}.{k}" if key else str(k)
            if k not in after:
                out.append(f"{where}remove {sub}")
            elif k not in before and isinstance(after[k], (dict, list)):
                out += describe(path, type(after[k])(), after[k], sub)   # a new table: list what goes in
            elif k not in before:
                out.append(f"{where}set {sub} = {_show(after[k])}")
            elif before[k] != after[k]:
                out += describe(path, before[k], after[k], sub)
        return out
    if isinstance(before, list) and isinstance(after, list):
        b = [_show(x) for x in before]
        a = [_show(x) for x in after]
        return ([f"{where}add to {key}: {x}" for x in a if x not in b]
                + [f"{where}remove from {key}: {x}" for x in b if x not in a])
    return [f"{where}set {key} = {_show(after)} (was {_show(before)})"]


def report(lines: list[str], nothing: str) -> None:
    for line in lines or [nothing]:
        print("  " + line)

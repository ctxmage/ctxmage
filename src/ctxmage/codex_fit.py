"""Observe automatic cuts without cancelling Codex turns or editing a live config."""
from pathlib import Path

from .config import MIN_FREE
from .transcript import read_new
from .transcript_codex import api_calls

STATE = "codex_compaction.json"


def observe(store, inp, *, before=None):
    """Compare the last input before a cut to the first input after its boundary.

    Check at the next prompt or before another cut within the same turn. Missing
    or delayed rollout data is inconclusive. Never compare two pre-cut totals.
    """
    sid = inp["session_id"]
    sessions = store.read_json(STATE, {}) or {}
    state = sessions.get(sid, {})
    if state.get("told") or (before is None and "offset" not in state and state.get("streak", 0) < 2):
        return
    path = inp["transcript_path"]
    if "offset" in state:
        offset = state["offset"]
        entries, _ = read_new(path, offset, stop=offset + 2_000_000)
        boundary = next((i for i, e in enumerate(entries) if e.get("type") == "compacted"), None)
        calls = api_calls(entries[boundary + 1:]) if boundary is not None else []
        if calls and calls[0].context_tokens:
            freed = state["before"] - calls[0].context_tokens
            state["streak"] = state.get("streak", 0) + 1 if freed < MIN_FREE else 0
            del state["offset"]
        elif before is not None:
            state["streak"] = 0
        else:
            return
    if before is not None:
        if state.get("streak", 0) >= 2:
            state = {"streak": 2}
        elif inp.get("trigger") == "auto" and before and Path(path).is_file():
            state.update(offset=Path(path).stat().st_size, before=before)
        else:
            state = {}
    elif state.get("streak", 0) >= 2:
        sessions[sid] = {"told": True}
        store.write_json(STATE, sessions)
        return ("ctxmage: two automatic Codex compactions each freed less than "
                f"{MIN_FREE:,} input tokens. Check your compaction settings and enabled tools. "
                "For older installations, rerun ctxmage setup --agent codex and start a new thread.")
    sessions[sid] = state
    store.write_json(STATE, sessions)

"""Keep Claude Code's auto-compact window above the fixed context, so compaction can free room.

The fixed context (system prompt, tool list, plugins, connectors, CLAUDE.md) is re-sent on every
request and compaction can't shrink it; `engine.session_base` measures it as the context of a
session's first API call. Typical setups carry 60-80K. Some carry far more (one report: ~275K,
mostly a synced tool list). Under ctxmage's 200K window Claude Code compacts at ~167K, so with
such a setup every compaction leaves the context over the line, and Claude Code gives up with
"Autocompact is thrashing".

Two guards:
- the window ctxmage writes is at least the largest fixed context seen plus room for a
  conversation (`window_for`), at setup (from recent sessions) and whenever a session shows a
  larger one (`raise_window`). A window the user set is never changed.
- a PreCompact hook blocks an automatic compaction that couldn't free real room (`futile`), as
  long as the context is still far from the model's limit; near the limit the API has refused or
  soon will, and blocking would fail the request instead. Claude Code then carries on uncompacted.
The docs don't say whether a running session picks up a changed window, so the block is what
protects the current session; the raised window certainly applies from the next one.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .compact_point import MARGIN, claude_trigger, native_1m

ROOM = 130_000          # conversation tokens a fitted window leaves before compaction
AFTER = 15_000          # what a compaction leaves besides the fixed part: summary + restored map
MIN_FREE = 40_000       # a compaction that frees less than this is not worth a model call
NEAR_LIMIT = 50_000     # this close to the model's context limit, never block
STEP = 50_000
FIXED_KEY = "claude_fixed_tokens"
NOTICE = "fit_notice.json"


def window_for(fixed: int, base: int) -> int:
    """The window to write: `base` (ctxmage's usual one) unless the fixed context needs more."""
    need = fixed + MARGIN + ROOM
    if need <= base:
        return base
    return min(1_000_000, -(-need // STEP) * STEP)


def limit_for(model: str) -> int:
    off = os.environ.get("CLAUDE_CODE_DISABLE_1M_CONTEXT", "") in ("1", "true")
    return 1_000_000 if native_1m(model) and not off else 200_000


def futile(context: int, fixed: int, trigger: int, model: str) -> bool:
    """Would this automatic compaction leave too little room under the trigger to be worth it?"""
    if fixed <= 0 or context >= limit_for(model) - NEAR_LIMIT:
        return False
    return trigger - (fixed + AFTER) < MIN_FREE


def recent_fixed(projects: Path, sessions: int = 20) -> int:
    """The largest fixed context among the most recent Claude Code sessions on this machine."""
    from .transcript import api_calls
    try:
        files = sorted(projects.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime)[-sessions:]
    except OSError:
        return 0
    best = 0
    for f in files:
        entries = []
        try:
            with open(f, "rb") as fh:
                for line in fh:
                    try:
                        entries.append(json.loads(line))
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if b'"usage"' in line and b'"assistant"' in line:
                        break
        except OSError:
            continue
        main = [c for c in api_calls(entries) if not c.sidechain]
        if main:
            best = max(best, main[0].context_tokens)
    return best


def raise_window(fixed: int) -> tuple[int, int] | None:
    """Record `fixed` and, if the window ctxmage wrote is too small for it, raise it in
    settings.json. Returns (old, new) when it raised it; None otherwise. Only a window ctxmage
    wrote and the user hasn't since changed is touched."""
    from .claude_setup import WINDOW_KEY, _claude_home, _user_set_window, save_setup_state, setup_state
    state = setup_state()
    if fixed <= state.get(FIXED_KEY, 0):
        return None
    state[FIXED_KEY] = fixed
    ours = state.get("claude_" + WINDOW_KEY)
    settings = _claude_home() / "settings.json"
    try:
        data = json.loads(settings.read_text(encoding="utf-8-sig")) if settings.exists() else {}
    except (OSError, ValueError):
        data = {}
    new = window_for(fixed, ours or 0)
    if ours is None or data.get(WINDOW_KEY) != ours or _user_set_window(data) or new <= ours:
        save_setup_state(state)
        return None
    data[WINDOW_KEY] = new
    settings.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    state["claude_" + WINDOW_KEY] = new
    save_setup_state(state)
    return ours, new


def note(store, session_id: str, fixed: int, raised: tuple[int, int] | None, blocked: bool) -> None:
    """Leave a message for this session's next prompt (`take_note`), at most once per session."""
    n = store.read_json(NOTICE, {}) or {}
    if session_id in n.get("told", []):
        return
    pending = n.get("pending") or {}
    n["pending"] = {"session": session_id, "fixed": fixed, "raised": raised or pending.get("raised"),
                    "blocked": blocked or pending.get("blocked", False)}
    store.write_json(NOTICE, n)


def take_note(store, session_id: str) -> str | None:
    s = store.read_json(NOTICE, {}) or {}
    n = s.get("pending")
    if not n or n.get("session") != session_id:
        return None
    s["pending"] = None
    s["told"] = (s.get("told") or [])[-50:] + [session_id]
    store.write_json(NOTICE, s)
    k = lambda v: f"{round(v / 1000)}K"
    text = (f"ctxmage: this setup sends about {k(n['fixed'])} tokens with every request before the "
            "conversation starts (system prompt, tools, plugins, connectors, CLAUDE.md). Compaction can't "
            "shrink that part.")
    if n.get("raised"):
        old, new = n["raised"]
        text += f" Auto-compact window raised from {k(old)} to {k(new)} so compaction has room to work"
        text += "; new sessions use it." if n.get("blocked") else "."
    if n.get("blocked"):
        text += " Until then ctxmage skips compactions that couldn't free room."
    return text + " Turning off plugins and connectors you don't use here makes every request smaller."


def check_session(store, session_id: str, transcript_path: str) -> None:
    """Stop hook: once per session, fit the window to this session's fixed context."""
    from . import engine
    fixed = engine.session_base(store, session_id, transcript_path)
    raised = raise_window(fixed) if fixed else None
    if raised:
        note(store, session_id, fixed, raised, blocked=False)


def pre_compact(store, inp: dict) -> bool:
    """PreCompact hook: True to block this automatic compaction because it couldn't free room."""
    from . import engine
    from .transcript import api_calls
    if inp.get("trigger") != "auto":
        return False
    entries = engine.tail_entries(inp["transcript_path"])
    main = [c for c in api_calls(entries) if not c.sidechain]
    if not main:
        return False
    fixed = engine.session_base(store, inp["session_id"], inp["transcript_path"])
    project = Path(inp["cwd"]) if inp.get("cwd") else None
    # The settings may hold a window this session hasn't picked up (a live reload is not
    # documented), but an automatic compaction only fires at or above the trigger in use.
    trigger = min(claude_trigger(main[-1].model, project, ours=-1), main[-1].context_tokens)
    if not futile(main[-1].context_tokens, fixed, trigger, main[-1].model):
        return False
    note(store, inp["session_id"], fixed, raise_window(fixed), blocked=True)
    store.append_jsonl("ledger.jsonl", {"kind": "compact_blocked", "session": inp["session_id"],
                                        "context": main[-1].context_tokens, "fixed": fixed, "trigger": trigger})
    return True

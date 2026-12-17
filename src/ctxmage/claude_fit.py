"""Keep Claude Code's auto-compact window above the fixed context, so compaction can free room.

The fixed context (system prompt, tool list, plugins, connectors, CLAUDE.md) is re-sent on every
request and compaction can't shrink it; `engine.session_base` measures it as the context of a
session's first API call. Typical setups carry 60-80K. Some carry far more (one report: ~275K,
mostly a synced tool list). Under ctxmage's 200K window Claude Code compacts at ~167K, so with
such a setup every compaction leaves the context over the line, and Claude Code gives up with
"Autocompact is thrashing".

Two guards:
- the window ctxmage writes is at least the largest recent eligible input plus room for a
  conversation (`window_for`), at setup (from recent sessions) and whenever a session shows a
  different one (`fit_window`). A window the user set is never changed.
- a PreCompact hook blocks an automatic compaction that couldn't free real room (`futile`), as
  long as the context is still far from the model's limit; near the limit the API has refused or
  soon will, and blocking would fail the request instead. Claude Code then carries on uncompacted.
- the context right after a compaction can be far above the first call's: connectors load tool
  definitions on demand, a compaction unloads them, and the agent loads them straight back. When a
  compaction comes within a few calls of the last one (`rebound`), its context is the real floor:
  the guard uses it, and the window is fitted to it, like a large fixed context.
The docs don't say whether a running session picks up a changed window, so the block is what
protects the current session; the raised window certainly applies from the next one.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .compact_point import MARGIN, claude_trigger, native_1m
from .config import MIN_FREE
from .settings_io import settings_lock, snapshot, write_json

ROOM = 130_000          # conversation tokens a fitted window leaves before compaction
AFTER = 15_000          # what a compaction leaves besides the fixed part: summary + restored map
NEAR_LIMIT = 50_000     # this close to the model's context limit, never block
STEP = 50_000
REBOUND_CALLS = 3       # a compaction this few calls after the last one is a rebound
REBOUND = "rebound.json"
TOOL_SEARCH = {"ToolSearch"}   # Claude Code's tool that loads deferred tool definitions
HISTORY = "claude_fit_samples"
FLOOR = "claude_window_floor"
MAX_AGE = 14 * 86400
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


def futile(context: int, fixed: int, trigger: int, model: str, *, observed=False) -> bool:
    """Would this automatic compaction leave too little room under the trigger to be worth it?"""
    if fixed <= 0 or context >= limit_for(model) - NEAR_LIMIT:
        return False
    return trigger - (fixed if observed else fixed + AFTER) < MIN_FREE


def recent_fixed(projects: Path, sessions: int = 20) -> int:
    """Ignore stale transcripts and inputs dominated by one-off user content."""
    from .engine import first_input
    cutoff = time.time() - MAX_AGE
    try:
        files = sorted((p.stat().st_mtime, p) for p in projects.glob("*/*.jsonl"))
    except OSError:
        return 0
    best = 0
    for modified, path in files[-sessions:]:
        if modified < cutoff:
            continue
        try:
            tokens, reliable = first_input(path)
        except OSError:
            continue
        if reliable:
            best = max(best, tokens)
    return best


def fit_window(fixed: int, session_id: str) -> tuple[int, int] | None:
    """Fit only our own window to recent independent sessions, under the setup lock."""
    from .claude_setup import WINDOW_KEY, _claude_home, _user_set_window, save_setup_state, setup_state
    # Atomic state reads allow a lock-free fast path for subsequent turns.
    current = setup_state()
    history = current.get(HISTORY, {})
    if "claude_" + WINDOW_KEY not in current or (
            session_id in history and history[session_id][1] >= fixed
            and all(v[0] > time.time() - MAX_AGE for v in history.values())):
        return None
    with settings_lock():
        state = setup_state()
        ours = state.get("claude_" + WINDOW_KEY)
        if ours is None:
            return None
        now = time.time()
        samples = {key: pair for key, pair in state.get(HISTORY, {}).items()
                   if pair[0] > now - MAX_AGE}
        if session_id in samples and samples == state.get(HISTORY) and samples[session_id][1] >= fixed:
            return None
        settings = _claude_home() / "settings.json"
        raw = snapshot(settings)
        if raw is None:
            return None
        data = json.loads(raw.decode("utf-8-sig"))
        if data.get(WINDOW_KEY) != ours or _user_set_window(data):
            return None
        samples[session_id] = [now, max(fixed, samples.get(session_id, [0, 0])[1])]
        state[HISTORY] = dict(list(samples.items())[-20:])
        peak = max(pair[1] for pair in state[HISTORY].values())
        # Older installations did not record the configured minimum. Keep
        # their window until setup can establish ownership of the floor.
        new = window_for(peak, state.setdefault(FLOOR, ours))
        if new != ours:
            data[WINDOW_KEY] = new
            write_json(settings, data, raw)
            state["claude_" + WINDOW_KEY] = new
        save_setup_state(state)
        return (ours, new) if new != ours else None


def note(store, session_id: str, fixed: int, raised: tuple[int, int] | None, blocked: bool,
         floor: int = 0) -> None:
    """Leave a message for this session's next prompt (`take_note`), at most once per session."""
    n = store.read_json(store.session_file(session_id, NOTICE), {}) or {}
    if session_id in n.get("told", []):
        return
    pending = n.get("pending") or {}
    n["pending"] = {"session": session_id, "fixed": fixed, "raised": raised or pending.get("raised"),
                    "blocked": blocked or pending.get("blocked", False),
                    "floor": max(floor, pending.get("floor") or 0)}
    store.write_json(store.session_file(session_id, NOTICE), n)


def take_note(store, session_id: str) -> str | None:
    s = store.read_json(store.session_file(session_id, NOTICE), {}) or {}
    n = s.get("pending")
    if not n or n.get("session") != session_id:
        return None
    s["pending"] = None
    s["told"] = (s.get("told") or [])[-50:] + [session_id]
    store.write_json(store.session_file(session_id, NOTICE), s)
    k = lambda v: f"{round(v / 1000)}K"
    if n.get("floor"):
        text = (f"ctxmage: right after a compaction this session is back at about {k(n['floor'])} tokens: "
                "tools that connectors load on demand are dropped by the compaction and loaded straight "
                "back, so compacting can't free room.")
    else:
        text = (f"ctxmage: this setup sends about {k(n['fixed'])} tokens with every request before the "
                "conversation starts (system prompt, tools, plugins, connectors, CLAUDE.md). Compaction "
                "can't shrink that part.")
    if n.get("raised"):
        old, new = n["raised"]
        if new < old:
            return (f"ctxmage: auto-compact window lowered from {k(old)} to {k(new)} "
                    "as older sessions aged out. New sessions use this window.")
        text += f" Auto-compact window raised from {k(old)} to {k(new)} so compaction has room to work"
        text += "; new sessions use it." if n.get("blocked") else "."
    if n.get("blocked"):
        text += " Until then ctxmage skips compactions that couldn't free room."
    return text + " Turning off plugins and connectors you don't use here makes every request smaller."


def check_session(store, session_id: str, transcript_path: str) -> None:
    """Stop hook: once per session, fit the window to this session's fixed context."""
    from . import engine
    fixed = engine.session_base(store, session_id, transcript_path, fitting=True)
    raised = fit_window(fixed, session_id) if fixed else None
    if raised:
        note(store, session_id, fixed, raised, blocked=False)


def since_compact(path: str) -> tuple[int | None, bool]:
    """(main-thread API calls since the latest compaction, whether the agent searched for tools
    since then). (None, False) before any compaction."""
    from .transcript import api_calls, stream_entries
    since, searched = None, False
    for entry, _ in stream_entries(path):
        if entry.get("subtype") == "compact_boundary":
            since, searched = 0, False
        elif since is not None and entry.get("type") == "assistant" and not entry.get("isSidechain"):
            since += sum(1 for call in api_calls([entry]) if not call.sidechain)
            content = (entry.get("message") or {}).get("content")
            searched |= isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") in TOOL_SEARCH
                for b in content)
    return since, searched


def rebound_floor(store, session_id: str, path: str, context: int) -> int:
    """The context this session returns to right after a compaction, once one has shown it (0 before).
    A compaction within REBOUND_CALLS calls of the last one, with a tool search in between, means
    the context refilled at once with tool definitions that connectors load on demand: every
    compaction drops them and the agent loads them straight back. A quick refill from new content
    (large file reads) is not a rebound: that compaction did free room. The floor holds while the context stays at or above it."""
    f = store.session_file(session_id, REBOUND)
    floor = (store.read_json(f, {}) or {}).get("floor", 0)
    since, searched = since_compact(path)
    if since is not None and since <= REBOUND_CALLS and searched:
        if context > floor:
            floor = context
            store.write_json(f, {"floor": floor, "at": time.time()})
    elif floor and context < floor:
        # below the floor, the reloaded tools are evidently not all back: compacting can free room
        floor = 0
        store.write_json(f, {"floor": 0, "at": time.time()})
    return floor


def pre_compact(store, inp: dict) -> bool:
    """PreCompact hook: True to block this automatic compaction because it couldn't free room."""
    from . import engine
    if inp.get("trigger") != "auto":
        return False
    path = inp["transcript_path"]
    latest = engine.latest_call(path)
    # Claude can launch PreCompact before flushing its first usage record.
    if not latest:
        for delay in (0.1, 0.25, 0.5):
            time.sleep(delay)
            latest = engine.latest_call(path)
            if latest:
                break
    if not latest:
        return False
    fixed = engine.session_base(store, inp["session_id"], path, fitting=True)
    reliable = bool(fixed)
    if not reliable:
        # A long opening prompt can be compacted. If it was followed by
        # a cut, use the observed post-cut context for this guard only.
        from .transcript import api_calls, stream_entries
        after_cut = False
        for entry, _ in stream_entries(path):
            if entry.get("subtype") == "compact_boundary":
                after_cut, fixed = True, 0
            elif after_cut:
                for call in api_calls([entry]):
                    if not call.sidechain and call.context_tokens:
                        fixed, after_cut = call.context_tokens, False
    floor = rebound_floor(store, inp["session_id"], path, latest.context_tokens)
    rebound = floor > (fixed if not reliable else fixed + AFTER)
    if rebound:
        fixed, reliable, observed = floor, True, True
    else:
        observed = not reliable
    project = Path(inp["cwd"]) if inp.get("cwd") else None
    # The settings may hold a window this session hasn't picked up (a live reload is not
    # documented), but an automatic compaction only fires at or above the trigger in use.
    trigger = min(claude_trigger(latest.model, project, ours=-1), latest.context_tokens)
    if not futile(latest.context_tokens, fixed, trigger, latest.model, observed=observed):
        return False
    try:
        raised = fit_window(fixed, inp["session_id"]) if reliable else None
    except (OSError, ValueError, RuntimeError):
        # A concurrent settings edit must not disable this session's guard.
        raised = None
    note(store, inp["session_id"], fixed, raised, blocked=True, floor=floor if rebound else 0)
    store.append_jsonl("ledger.jsonl", {"kind": "compact_blocked", "session": inp["session_id"],
                                        "context": latest.context_tokens, "fixed": fixed, "trigger": trigger,
                                        "rebound": rebound})
    return True

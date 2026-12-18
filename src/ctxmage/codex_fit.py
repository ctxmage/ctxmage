"""Observe automatic cuts without cancelling Codex turns or editing a live config."""
from pathlib import Path

from .config import MIN_FREE
from .transcript import stream_entries
from .transcript_codex import api_calls

STATE = "codex_compaction.json"
REFILL_CALLS = 3
# A substantial tool result can explain a quick refill without a tool reload.
LARGE_OUTPUT_CHARS = 40_000
GUIDANCE = ("Context refilled within a few calls after two automatic compactions. "
            "Check for tools or large outputs that were reloaded. Request only the "
            "specific tools or excerpts needed for the next step.")


def _result(path, state, auto):
    """Classify the previous cut. Only a new automatic cut confirms a rapid refill.

    Rollouts can include both token_count and token_usage_record for a response.
    Let the transcript parser deduplicate them. Keep only usage, never tool data.
    """
    usage = []
    calls = []
    output_chars = 0
    for entry, end in stream_entries(path, state["offset"]):
        state["offset"] = end
        kind = entry.get("type")
        if kind == "compacted":
            state["boundary"] = True
            continue
        if not state.get("boundary"):
            continue
        payload = entry.get("payload") or {}
        event = payload.get("type")
        if kind == "event_msg" and event == "user_message":
            return "normal"
        if kind == "response_item" and event in ("function_call_output", "custom_tool_call_output"):
            output = payload.get("output") or ""
            output_chars += len(output if isinstance(output, str) else str(output))
        if kind != "token_usage_record" and not (kind == "event_msg" and event == "token_count"):
            continue
        # Bound work even for a rollout full of duplicate usage notifications.
        if len(usage) >= 32:
            return "normal"
        usage.append(entry)
        calls = api_calls(usage)
        if not calls or not calls[0].context_tokens:
            continue
        if state["before"] - calls[0].context_tokens < MIN_FREE:
            return "low"
        if not auto or len(calls) > REFILL_CALLS:
            return "normal"
    if not calls or not calls[0].context_tokens:
        return None
    if (output_chars < LARGE_OUTPUT_CHARS and len(calls) >= 2
            and state["before"] - calls[-1].context_tokens < MIN_FREE):
        return "refill"
    return "normal"


def observe(store, inp, *, before=None):
    """Check at the next prompt or before another cut within the same turn."""
    sid = inp["session_id"]
    name = store.session_file(sid, STATE)
    state = store.read_json(name, {})
    if state.get("told") or (before is None and "offset" not in state and state.get("streak", 0) < 2):
        return
    path = inp["transcript_path"]
    auto = bool(before and inp.get("trigger") == "auto")
    if "offset" in state:
        result = _result(path, state, auto)
        if result is None and before is None:
            store.write_json(name, state)
            return
        if result in ("low", "refill"):
            streak = state.get("streak", 0) if state.get("result", "low") == result else 0
            state = {"streak": streak + 1, "result": result}
        else:
            state = {}
    if state.get("streak", 0) >= 2:
        if before is None:
            return _warn(store, name, state)
    elif auto and Path(path).is_file():
        state.update(offset=Path(path).stat().st_size, before=before)
    else:
        state = {}
    store.write_json(name, state)


def take_refill_warning(store, sid):
    """Warn before the next model call when SessionStart follows a compact."""
    name = store.session_file(sid, STATE)
    state = store.read_json(name, {})
    if state.get("streak", 0) >= 2 and state.get("result") == "refill":
        return _warn(store, name, state)


def _warn(store, name, state):
    store.write_json(name, {"told": True})
    if state.get("result") == "refill":
        return ("ctxmage: context quickly refilled after two automatic Codex compactions. "
                "If you enabled the growth limit, run ctxmage setup --agent codex with "
                "CTXMAGE_CODEX_GROWTH_LIMIT=0 and start a new thread.")
    return ("ctxmage: two automatic Codex compactions each freed less than "
            f"{MIN_FREE:,} input tokens. Check your compaction settings and enabled tools. "
            "For older installations, rerun ctxmage setup --agent codex and start a new thread.")

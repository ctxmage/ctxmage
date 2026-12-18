"""Hook entry point: `python -m ctxmage.hooks <Event> [claude|codex]` with the hook JSON on stdin.

Hooks must never break a session: every failure is logged to .ctxmage/errors.log
and the hook exits 0 with no output.
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback

from . import engine, health, recovery


def _out(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj))


def on_stop(inp, store, cfg):
    return _finish_turn(inp, store, cfg, "Stop")


def on_session_end(inp, store, cfg):
    """Flush synchronously before a short agent session exits."""
    return _finish_turn(inp, store, cfg, "SessionEnd")


def _finish_turn(inp, store, cfg, event):
    issue = None
    go, convo = engine.should_build(store, cfg, inp["session_id"], inp["transcript_path"])
    pending = event == "SessionEnd" and recovery.marker(store, inp["session_id"]).is_file()
    if not go and not pending:  # short session: no restore will happen, so the map would be pure overhead
        store.append_jsonl("hook.log", {"at": time.time(), "event": event, "session": inp["session_id"],
                                        "skipped": "below build_min_tokens", "convo_tokens": convo})
    else:
        if event == "Stop":
            time.sleep(1.5)  # the transcript can lag Stop; SessionEnd has a short deadline
        from .builders import HeuristicBuilder
        s = engine.build(store, cfg, inp["session_id"], inp["transcript_path"],
                         inp.get("last_assistant_message"), record_session=False,
                         lock_timeout=0 if event == "Stop" else 0.25,
                         builder=HeuristicBuilder() if pending else None)
        store.append_jsonl("hook.log", {"at": time.time(), "event": event, **s})
        if s.get("fallbacks") or s.get("note"):
            issue = "builder fallback"
    if event == "Stop" and AGENT == "claude":
        from . import claude_fit
        claude_fit.check_session(store, inp["session_id"], inp["transcript_path"])
    if event == "Stop":
        _telemetry(store, cfg, inp)
    return issue


def _telemetry(store, cfg, inp):
    """Usage reports (TELEMETRY.md). Never lets a failure reach the session."""
    try:
        from . import telemetry
        result = telemetry.tick(store, cfg, inp["session_id"], inp.get("transcript_path") or "")
    except Exception as e:  # noqa: BLE001
        result = f"error: {type(e).__name__}"
    if result not in ("off", "queued"):
        store.append_jsonl("hook.log", {"at": time.time(), "event": "telemetry", "result": result})


def _context(event, text, note=None):
    msg = f"ctxmage: restored context from the map ({len(text)} chars)."
    _out({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text},
          "systemMessage": msg + (" " + note if note else "")})


def on_session_start(inp, store, cfg):
    src = inp.get("source")
    if src == "clear":
        text = engine.consume_pending(store, cfg, inp["session_id"], inp.get("transcript_path"), agent=AGENT)
    elif src == "compact":
        _clear_due(store, inp["session_id"])
        text = engine.restore_after_compact(store, cfg, inp["session_id"], inp.get("transcript_path"), agent=AGENT)
    elif AGENT == "codex" and src == "startup":
        # Codex (VS Code) has no /clear: a reset is taken by the next new thread instead
        text = engine.consume_pending(store, cfg, inp["session_id"], inp.get("transcript_path"), agent=AGENT)
    else:
        return
    if AGENT == "codex" and src == "compact":
        from . import codex_fit
        note = codex_fit.take_refill_warning(store, inp["session_id"])
        if note:
            guidance = codex_fit.GUIDANCE
            if not cfg.restore_on_compact:
                _out({"systemMessage": note})
            elif text:
                _context("SessionStart", guidance + "\n\n" + text, note)
            else:
                _out({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                             "additionalContext": guidance}, "systemMessage": note})
            return
    if text:
        _context("SessionStart", text)


# SessionStart(compact) restores before the next model request on current Codex.
# PostCompact marks a fallback for older clients that only restore on the next user prompt.
RESTORE_DUE = "restore_due.json"


def _clear_due(store, session_id):
    store.p(store.session_file(session_id, RESTORE_DUE)).unlink(missing_ok=True)


def on_post_compact(inp, store, cfg):
    store.write_json(store.session_file(inp["session_id"], RESTORE_DUE), time.time())


def on_user_prompt(inp, store, cfg):
    store.write_json("last_session.json", {"session_id": inp["session_id"], "agent": AGENT,
                                           "transcript_path": inp["transcript_path"], "at": time.time()})
    from . import claude_fit, codex_fit
    note = claude_fit.take_note(store, inp["session_id"]) if AGENT == "claude" else codex_fit.observe(store, inp)
    warning = health.warning(store, inp["session_id"])
    note = " ".join(m for m in (warning, note) if m)
    due = store.read_json(store.session_file(inp["session_id"], RESTORE_DUE))
    if due is not None:
        _clear_due(store, inp["session_id"])
        if time.time() - due < engine.PENDING_TTL_S * 4:
            text = engine.restore_after_compact(store, cfg, inp["session_id"], inp.get("transcript_path"), agent=AGENT)
            if text:
                _context("UserPromptSubmit", text, note)
                return
    msg = engine.nudge(store, cfg, inp["session_id"], inp["transcript_path"])
    msg = "\n".join(m for m in (note, msg) if m)
    if msg:
        _out({"systemMessage": msg})


def on_pre_compact(inp, store, cfg):
    if AGENT == "claude":
        from . import claude_fit
        if claude_fit.pre_compact(store, inp):
            # proactive compaction only (claude_fit.futile never blocks near the limit): Claude Code carries on
            _out({"decision": "block", "reason": "ctxmage: compaction can't free room under this "
                  "auto-compact window, because what every request carries (the fixed context, or "
                  "tools loaded straight back after the last compaction) fills it; skipped."})
            return
    before = engine.note_precompact(store, cfg, inp["session_id"], inp["transcript_path"], inp.get("trigger"))
    # A busy builder can still publish after the cut. Steer with the last
    # committed map rather than spending the hook budget waiting for it.
    result = engine.build(store, cfg, inp["session_id"], inp["transcript_path"],
                          record_session=False, lock_timeout=1.0)
    if result.get("skipped"):
        store.append_jsonl("hook.log", {"at": time.time(), "event": "PreCompact", **result})
    if AGENT == "codex":
        from . import codex_fit
        codex_fit.observe(store, inp, before=before)
        return
    if not cfg.steer_compact or inp.get("custom_instructions"):
        return
    sys.stdout.write(engine.compact_instructions(store, cfg)[:9500])
    store.append_jsonl("ledger.jsonl", {"at": time.time(), "kind": "compact_steer",
                                        "session": inp["session_id"], "trigger": inp.get("trigger")})


def on_recover(inp, store, cfg):
    recovery.run(store, cfg)


HANDLERS = {"Recover": on_recover, "Stop": on_stop, "SessionEnd": on_session_end, "SessionStart": on_session_start,
            "UserPromptSubmit": on_user_prompt, "PreCompact": on_pre_compact,
            "PostCompact": on_post_compact}
AGENT = "claude"  # `ctxmage-hook <Event> codex` when registered in ~/.codex/hooks.json


def utf8_stdio() -> None:
    """Hook JSON and our output are UTF-8; Windows would otherwise use the ANSI code page."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv=None) -> int:
    argv = argv or sys.argv[1:]
    global AGENT
    event = argv[0] if argv else ""
    store = None
    inp = {}
    try:
        utf8_stdio()
        buf = getattr(sys.stdin, "buffer", None)
        raw = buf.read().decode("utf-8", "replace") if buf is not None else sys.stdin.read()
        inp = json.loads(raw or "{}")
        # the agent comes from the command line; without it, from where the transcript lives
        AGENT = argv[1] if len(argv) > 1 else engine.agent_of(inp.get("transcript_path"))
        os.environ["CTXMAGE_AGENT"] = AGENT
        store, cfg = engine.open_store(inp.get("cwd"))
        issue = HANDLERS[event](inp, store, cfg)
        if event != "Recover":
            health.record(store, inp["session_id"], event, issue)
    except Exception as exc:
        try:
            if store is None and inp.get("session_id"):
                from .store import Store
                store = Store(inp.get("cwd") or os.getenv("CLAUDE_PROJECT_DIR") or os.getcwd())
            if store is not None:
                store.append_jsonl("errors.log", {"at": time.time(), "event": event,
                                                  "error": traceback.format_exc()[-2000:]})
                sid = inp.get("session_id", "")
                health.record(store, sid, event, type(exc).__name__)
                if event == "UserPromptSubmit":
                    message = health.warning(store, sid)
                    if message:
                        _out({"systemMessage": message})
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

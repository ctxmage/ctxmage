"""Operations shared by hooks and the CLI."""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path

from . import billing, recovery, transcript_codex
from .builders import builder_for
from .build_commit import historical_segments, previously_built, recover_rewrite, segment
from .builders.heuristic import RULE_PREFIX
from .config import Config, load_config
from .pricing import PRICING
from .backends import backend_for
from .store import ROOT_ID, ContextMap, Store
from .transcript import Turn, api_calls, extract_turns, last_context_tokens, read_new, stream_entries, user_text

PENDING = "pending_rehydrate.json"
SEGMENTS = "segments.jsonl"
RESTORE_FILE = "restore.md"
PRECOMPACT = "precompact.json"
PENDING_TTL_S = 30 * 60


def load_env_file(path: str) -> None:
    """KEY=VALUE lines -> os.environ (only keys not already set)."""
    p = Path(os.path.expanduser(path))
    if not path or not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            k = k.strip()
            if k not in os.environ:
                billing.ENV_FILE_KEYS.add(k)
            os.environ.setdefault(k, v.strip().strip('"').strip("'"))


def open_store(project_dir: str | None) -> tuple[Store, Config]:
    store = Store(project_dir or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    load_env_file(os.environ.get("CTXMAGE_ENV_FILE", "~/.config/ctxmage/env"))
    cfg = load_config(store.dir)
    return store, cfg


def agent_of(transcript_path: str | None) -> str:
    """claude | codex, from where the transcript lives (Codex rollouts sit under ~/.codex)."""
    p = str(transcript_path or "").replace("\\", "/")
    return "codex" if ("/.codex/" in p or Path(p).name.startswith("rollout-")) else "claude"


def ctxmage_cmd() -> str:
    """How a shell in the session can run the CLI: `ctxmage` when it is on PATH (Claude Code adds
    the plugin's bin/), else the launcher's absolute path (Codex)."""
    import shutil
    if os.environ.get("CTXMAGE_AGENT", "claude") != "codex" or shutil.which("ctxmage"):
        return "ctxmage"  # keeps Claude's `Bash(ctxmage:*)` allow rule matching
    from .codex_setup import cli_command
    return cli_command()


# ---- build ---------------------------------------------------------------

def build(store: Store, cfg: Config, session_id: str, transcript_path: str,
          last_assistant_message: str | None = None, builder=None, *, record_session: bool = True,
          lock_timeout: float | None = None, recovering: bool = False) -> dict:
    """Fold every new turn of this session's transcript into the project map."""
    summary = {"session": session_id, "turns": 0, "added": 0, "updated": 0, "linked": 0,
               "fallbacks": 0, "usd": 0.0}
    if recovering:
        summary["recovering"] = True
    journal = store.session_file(session_id, "build.json")
    lock = store.session_file(session_id, "build.lock")
    requests = store.p(store.session_file(session_id, "pending"))
    path = Path(transcript_path)
    queued = False
    while True:
        with store.lock(lock, timeout=lock_timeout) as acquired:
            if not acquired:
                if queued or recovering:
                    return {**summary, "skipped": "build_in_progress"} if not summary["turns"] else summary
                # Hand off the hook-only answer at its own transcript boundary.
                # Retry once without waiting in case the owner just released.
                end = path.stat().st_size if path.exists() else 0
                name = f"{end:020d}-{'answer' if last_assistant_message else 'flush'}.json"
                store.write_json(store.session_file(session_id, "pending/" + name), last_assistant_message)
                recovery.remember(store, session_id, path)
                queued = True
                last_assistant_message = None
                lock_timeout = 0
                continue
            if recovering:
                tracked = recovery.marker(store, session_id).exists()
                if not tracked:
                    return {**summary, "skipped": "already_recovered"}
                if path.resolve() != path or not path.is_file() or not path.stat().st_size:
                    raise FileNotFoundError("Recovery transcript unavailable")
            else:
                tracked = recovery.remember(store, session_id, path)
            batch = store.read_json(journal)
            cur = (store.read_json("cursors.json", {}) or {}).get(session_id, {})
            if batch and batch["start"] == cur.get("offset", 0) and batch["initial"] == cur.get("segments", 0):
                _fold(store, cfg, session_id, transcript_path, last_assistant_message, builder,
                      record_session, summary, journal, batch)
            elif batch:
                store.p(journal).unlink(missing_ok=True)
            before = path.stat().st_size if path.exists() else 0
            # Fold queued answers before later prompts can claim them. Leave
            # requests on disk until their cursor has been published.
            for request in sorted(requests.glob("*.json")):
                end = int(request.name.split("-", 1)[0])
                if end > before:
                    if not path.exists() or path.stat().st_size < end:
                        request.unlink(missing_ok=True)  # truncated transcript
                    continue
                cur = (store.read_json("cursors.json", {}) or {}).get(session_id, {})
                if end >= cur.get("offset", 0):
                    answer = store.read_json(str(request.relative_to(store.dir)))
                    _fold(store, cfg, session_id, transcript_path, answer, builder,
                          record_session, summary, journal, None, stop=end)
                request.unlink(missing_ok=True)
            _fold(store, cfg, session_id, transcript_path, last_assistant_message, builder,
                  record_session, summary, journal, None, stop=before)
            if path.exists() and path.stat().st_size > before and not any(requests.glob("*.json")):
                _fold(store, cfg, session_id, transcript_path, None, builder,
                      record_session, summary, journal, None)
            if tracked and not any(requests.glob("*.json")):
                recovery.finish(store, session_id)
        # Check after unlocking to close the race with a skipping hook.
        if not any(requests.glob("*.json")):
            break
        last_assistant_message = None
        queued = True
        lock_timeout = 0
    return summary


def _fold(store, cfg, session_id, transcript_path, last_assistant_message, builder,
          record_session, summary, journal, batch, *, stop=None):
    cur = (store.read_json("cursors.json", {}) or {}).get(session_id, {})
    checkpoint = cur.get("offset", 0)
    previous_offset = batch.get("read_from", checkpoint) if batch else checkpoint
    # Hash exactly the complete records consumed by the parser. Include the
    # replayed open turn separately so a changed prefix invalidates the cursor.
    digest = hashlib.sha256()
    positions: list[int] = []
    entries, offset = read_new(transcript_path, previous_offset, positions=positions,
                               stop=batch["end"] if batch else stop, digest=digest)
    idle = offset == previous_offset and not entries and not last_assistant_message and not batch
    start = cur.get("open_start") if previous_offset else None
    prefix = []
    prior_digest = hashlib.sha256()
    if start is not None and not idle:
        prefix, _ = read_new(transcript_path, start, stop=previous_offset, digest=prior_digest)
    completed, reserved = [], 0
    if batch:
        valid_prefix = prior_digest.hexdigest() == batch.get("prefix")
        if valid_prefix and offset == batch["end"] and batch.get("digest") == digest.hexdigest():
            last_assistant_message = batch["last"]
            completed = batch["completed"]
            reserved = batch["reserved"] + len(completed)
        else:
            reserved, completed = recover_rewrite(store, session_id, batch)
            summary["recovered_rewrite"] = True
            # Discard the old end bound and assistant fallback. Re-read from
            # the last cursor unless the underlying open turn also changed.
            if not valid_prefix or offset < previous_offset:
                previous_offset, start, prefix = 0, None, []
                prior_digest = hashlib.sha256()
            digest = hashlib.sha256()
            positions = []
            entries, offset = read_new(transcript_path, previous_offset, positions=positions, digest=digest)
            batch = None
    prev = store.read_json("last_session.json", {}) or {}
    if record_session or (not prev and not summary.get("recovering")):
        store.write_json("last_session.json", {"session_id": session_id, "transcript_path": transcript_path,
                                               "agent": (prev.get("agent") or agent_of(transcript_path))
                                               if prev.get("session_id") == session_id
                                               else agent_of(transcript_path), "at": time.time()})
    if idle:
        return summary
    nseg = int(cur.get("segments", 0))
    cursor = {"offset": offset, "segments": nseg, "open_start": None}
    if offset < previous_offset or (positions and positions[0] < previous_offset):
        prefix, start = [], None
    codex = transcript_codex.is_codex(prefix or entries)

    def prompt(entry):
        if codex:
            if entry.get("type") == "response_item":
                return transcript_codex.user_prompt(entry.get("payload") or {})
            return None
        return user_text(entry)

    if prefix and prompt(prefix[0]):
        cursor["open_start"] = start
        cursor["fallback"] = cur.get("fallback")
    for entry, position in zip(entries, positions):
        if prompt(entry):
            cursor["open_start"] = position
            cursor.pop("fallback", None)

    _, prior = extract_turns(prefix) if prefix else ([], None)
    turns, open_turn = extract_turns(prefix + entries)
    if open_turn is not None:
        if not open_turn.assistant and last_assistant_message and not cursor.get("fallback"):
            open_turn.assistant.append(last_assistant_message)
            open_turn.events.append(("text", last_assistant_message, None))
            cursor["fallback"] = last_assistant_message
        turns.append(open_turn)
    if prior is not None and turns and cur.get("open_built", True):
        first = turns.pop(0)
        fallback = cur.get("fallback")
        events = first.events[len(prior.events):]
        if fallback:
            events = [event for event in events if event != ("text", fallback, None)]
        errors = first.errors - prior.errors
        if events or errors:
            turns.insert(0, replace(
                first, events=events, errors=errors, continuation=True,
                assistant=[text for kind, text, _ in events if kind == "text"],
                tools=first.tools[len(prior.tools):],
                answers=first.answers[len(prior.answers):],
                files=[path for path in first.files if path not in prior.files],
            ))
    if open_turn is not None:
        same_turn = prior is not None and cursor["open_start"] == start
        if not open_turn.events and not open_turn.errors and turns and turns[-1] is open_turn:
            turns.pop()  # wait for a response before paying to build a prompt-only turn
        cursor["open_built"] = bool(open_turn.events or open_turn.errors
                                    or (same_turn and cur.get("open_built", True)))
    if turns and builder is None:
        builder, note = builder_for(cfg)
        if note:
            summary["note"] = note
    if turns and batch is None:
        batch = {"initial": nseg, "start": checkpoint, "read_from": previous_offset, "end": offset,
                 "last": last_assistant_message, "digest": digest.hexdigest(), "prefix": prior_digest.hexdigest(),
                 "reserved": reserved - len(completed), "completed": completed}
    remaining = Counter(completed)
    if nseg and (not previous_offset or offset < previous_offset or (positions and positions[0] < previous_offset)):
        remaining.update(historical_segments(store, session_id, nseg))
    nseg += reserved
    for t in (seg for turn in turns for seg in turn.parts()):
        if previously_built(t, remaining):
            continue
        nseg += 1
        accepted, cost = segment(store, session_id, t, nseg, builder, batch, journal)
        summary["turns"] += 1
        summary["added"] += len(accepted["add"])
        summary["updated"] += len(accepted["update"])
        summary["linked"] += len(accepted["link"])
        summary["fallbacks"] += 1 if accepted.get("fallback") else 0
        summary["usd"] += cost
    cursor["segments"] = nseg
    with store.lock():
        cursors = store.read_json("cursors.json", {}) or {}
        cursors[session_id] = cursor
        store.write_json("cursors.json", cursors)
    store.p(journal).unlink(missing_ok=True)


# ---- rehydrate -------------------------------------------------------------

def pinned_nodes(cmap: ContextMap, focus: str | None) -> list[str]:
    """Always-included nodes, highest priority first: the user's standing rules, focus branch,
    open tasks and questions, recent decisions, most recently touched nodes."""
    live = [n for n in cmap.nodes.values() if n.id != ROOT_ID and n.kind != "file" and n.status != "superseded"]
    recent = sorted(live, key=lambda n: -n.updated_at)
    out: list[str] = [n.id for n in recent if n.kind == "decision" and n.topic.startswith(RULE_PREFIX)][:12]
    if focus and focus in cmap.nodes:
        out += cmap.path(focus)[1:] + [focus] + cmap.children(focus)[:6]
    out += [n.id for n in recent if n.kind in ("task", "question") and n.status == "open"][:8]
    out += [n.id for n in recent if n.kind == "decision"][:6]
    out += [n.id for n in recent[:5]]
    seen, uniq = set(), []
    for i in out:
        if i not in seen:
            seen.add(i)
            uniq.append(i)
    return uniq


def resolve_focus(cmap: ContextMap, focus: str | None) -> str | None:
    if not focus:
        return None
    if focus in cmap.nodes:
        return focus
    f = focus.lower()
    hits = [n for n in cmap.nodes.values() if f in n.topic.lower()]
    return max(hits, key=lambda n: n.updated_at).id if hits else None


def rehydration_text(store: Store, cfg: Config, *, focus: str | None = None, query: str = "",
                     budget: int | None = None, restore: str = RESTORE_FILE,
                     recent: list[Turn] | None = None, preamble: str = "") -> tuple[str, dict]:
    cmap = store.load_map()
    fid = resolve_focus(cmap, focus or (store.read_json("focus.json", {}) or {}).get("id"))
    q = " ".join(x for x in [cmap.nodes[fid].topic if fid else "", focus or "", query] if x)
    backend = backend_for(cfg)
    sel = backend.select(cmap, q, budget or cfg.rehydrate_budget, pinned_nodes(cmap, fid))
    hub = cmap.nodes.get("files")
    files = sorted((cmap.nodes[i] for i in cmap.children("files")), key=lambda n: -n.updated_at)[:10] if hub else []
    root = cmap.nodes[ROOT_ID]
    cx = ctxmage_cmd()
    head = (f"# Context map: {root.topic}\n"
            "This session was restored from a context map of earlier work (selected by relevance, "
            "not a full history). Lines are `[n] path > topic: (kind) details`. If you need a "
            "detail that is missing or vague here (exact numbers, errors, wording, a reason), run "
            f"`{cx} recall \"<query>\"` in the shell before asking the user: it returns the matching map "
            f"nodes plus transcript excerpts from before the reset. `{cx} node <id>` shows one node's "
            f"evidence; a fuller restore is in .ctxmage/{restore}.\n")
    if fid:
        head += f"Current focus: {cmap.nodes[fid].topic}\n"
    body = sel.text
    def rel(p: str) -> str:
        try:
            return str(Path(p).relative_to(store.project))
        except ValueError:
            return p.replace(os.path.expanduser("~"), "~")
    tail = ("\n\nFiles in play: " + ", ".join(rel(n.topic) for n in files)) if files else ""
    limit = cfg.rehydrate_max_chars
    marker = "…[truncated to fit]"
    # Keep room for the map header and the highest-ranked line before
    # allocating space to complete excerpts, newest first.
    first = body.partition("\n")[0]
    room = limit - len(preamble) - len(head) - 1 - len(first)
    if first != body or tail:
        room -= len(marker) + 1
    excerpt = _pending_excerpt(recent, room) if recent else ""
    text = preamble + excerpt + head + "\n" + body + tail
    if len(text) > limit:
        end = text.rfind("\n", 0, max(0, limit - len(marker)))
        if end >= 0:
            text = text[:end] + "\n" + marker
        else:
            text = marker if len(marker) <= limit else ""
    meta = {"focus": fid, "nodes": len(sel.node_ids), "node_ids": list(sel.node_ids)[:200],
            "map_nodes": len(cmap.nodes), "backend": backend.name,
            "chars": len(text), "est_tokens": int(len(text) / 3.6)}
    return text, meta


def _pending_resets(store: Store) -> list[dict]:
    return store.read_json(PENDING, []) or []


def _take_reset(store: Store, session_id: str, agent: str, *, compact: bool = False) -> dict | None:
    with store.lock():
        requests = _pending_resets(store)
        live = [p for p in requests if time.time() - p.get("created", 0) <= PENDING_TTL_S]
        match = next((p for p in reversed(live) if (p.get("agent") or "claude") == agent
                      and (p.get("from_session") == session_id) == compact), None)
        if match is not None:
            live.remove(match)
        if live != requests:
            store.write_json(PENDING, live)
        return match


def request_reset(store: Store, cfg: Config, focus: str | None, budget: int | None = None, *,
                  session_id: str | None = None, transcript_path: str | None = None) -> dict:
    last = ({"session_id": session_id, "transcript_path": transcript_path} if session_id is not None
            else store.read_json("last_session.json", {}) or {})
    ctx, query = 0, ""
    if last.get("transcript_path"):
        build(store, cfg, last["session_id"], last["transcript_path"], record_session=False)
        entries, _ = read_new(last["transcript_path"], 0)
        ctx = last_context_tokens(entries)
        query = last_real_prompt(entries)
    pending = {"focus": focus, "budget": budget or cfg.rehydrate_budget, "from_session": last.get("session_id"),
               "from_transcript": last.get("transcript_path"), "ctx_before": ctx, "query": query,
               "agent": last.get("agent") or agent_of(last.get("transcript_path")),
               "created": time.time()}
    with store.lock():
        requests = [p for p in _pending_resets(store)
                    if time.time() - p.get("created", 0) <= PENDING_TTL_S
                    and (p.get("agent") or "claude", p.get("from_session"))
                    != (pending["agent"], pending["from_session"])]
        store.write_json(PENDING, requests + [pending])
    return pending


def last_real_prompt(entries: list[dict], max_chars: int = 600) -> str:
    """The user's last prompt that is not a ctxmage command (used to rank the restore)."""
    turns, open_turn = extract_turns(entries)
    for t in reversed(turns + ([open_turn] if open_turn else [])):
        if "ctxmage" not in t.user and not t.user.lstrip().startswith("/"):
            return t.user[:max_chars]
    return ""


def consume_pending(store: Store, cfg: Config, session_id: str, transcript_path: str | None = None,
                    agent: str | None = None) -> str | None:
    """Inject a reset requested by the same agent into a fresh session."""
    pending = _take_reset(store, session_id, agent or agent_of(transcript_path))
    if pending is None:
        return None
    restore = store.session_file(session_id, RESTORE_FILE)
    text, meta = rehydration_text(store, cfg, restore=restore, focus=pending.get("focus"), query=pending.get("query") or "",
                                  budget=pending.get("budget"))
    # the hook can inject ~10k chars; the larger restore goes to a file the session can Read
    full, fmeta = rehydration_text(store, Config(**{**cfg.__dict__, "rehydrate_max_chars": 40_000}),
                                   focus=pending.get("focus"), query=pending.get("query") or "",
                                   budget=cfg.restore_file_budget)
    store._atomic_write(restore, full)
    store._atomic_write(RESTORE_FILE, full)  # latest restore for older clients
    meta["file_chars"] = fmeta["chars"]
    store.append_jsonl("ledger.jsonl", {"at": time.time(), "kind": "rehydrate", "session": session_id,
                                        "transcript_path": transcript_path,
                                        "from_session": pending.get("from_session"),
                                        "from_transcript": pending.get("from_transcript"),
                                        "ctx_before": pending.get("ctx_before", 0), **meta})
    return text


def compact_instructions(store: Store, cfg: Config) -> str:
    """PreCompact: steer the built-in summary with the map (stdout becomes instructions).
    The summary is kept short on purpose: after the compact, ctxmage restores the map-selected
    context and `ctxmage recall` serves the details, so the summary only needs the thread.
    compact_summary = "minimal" asks for a single sentence: the map and recall carry everything."""
    if cfg.compact_summary == "minimal":
        return (f"OVERRIDE: ignore the usual summary structure. Your entire summary must be exactly this "
                f"one sentence and nothing else: \"{MINIMAL_SUMMARY}\" Right after the compact a "
                "context map of this work is restored and `ctxmage recall` serves every detail, so "
                "nothing else is needed.")
    text, _ = rehydration_text(store, cfg, budget=1200)
    return ("Keep this summary short (at most ~600 words): the current goal, what was being done "
            "right before the compact, open tasks and questions, the latest decisions, and the files "
            "in play. Do not reproduce details, numbers, errors or code: right after the compact a "
            "context map of earlier work is restored, and `ctxmage recall \"<query>\"` returns exact "
            "details from before the compact. Use this map to decide what matters; drop anything it "
            "shows as done or superseded.\n\n" + text)


MINIMAL_SUMMARY = "Context is restored from the ctxmage map."
MINIMAL_PREAMBLE = ("The compact summary above is deliberately a single sentence: this context map is "
                    "the only record of the conversation so far. Before you continue or answer, run "
                    "`{cx} recall \"<query>\"` for anything you need from earlier (what was being done, "
                    "exact values, file states, decisions); do not guess or ask the user first.\n\n")


def note_precompact(store: Store, cfg: Config, session_id: str, transcript_path: str, trigger: str | None) -> int:
    """PreCompact: remember the context size the compaction is about to drop."""
    latest = latest_call(transcript_path)
    ctx = latest.context_tokens if latest else 0
    store.write_json(store.session_file(session_id, PRECOMPACT),
                     {"ctx_before": ctx, "at": time.time(), "trigger": trigger,
                      "end": Path(transcript_path).stat().st_size if Path(transcript_path).exists() else 0})
    return ctx


def _pending_turns(store, session_id, transcript_path, end):
    """Only count complete transcript lines available at PreCompact."""
    cursor = store.read_json("cursors.json", {}).get(session_id, {})
    offset = cursor.get("offset", 0)
    if not transcript_path or offset >= end:
        return []
    start = cursor.get("open_start")
    entries, complete = read_new(transcript_path, offset if start is None else start, stop=end)
    if complete <= offset:
        return []
    turns, last = extract_turns(entries)
    if last:
        turns.append(last)
    return turns[-3:]


def _pending_excerpt(turns, room):
    heading = "Recent conversation still being mapped (historical excerpts):\n"
    room -= len(heading) + 1
    blocks = []
    for turn in reversed(turns):
        lines = ["User: " + turn.user[:200]]
        if turn.assistant:
            lines.append("Assistant: " + turn.assistant[-1][-350:])
        if turn.files:
            lines.append("Files: " + ", ".join(turn.files[-3:])[:150])
        block = "\n".join(lines) + "\n"
        if len(block) > room:
            break
        blocks.append(block)
        room -= len(block)
    return heading + "".join(reversed(blocks)) + "\n" if blocks else ""


def restore_after_compact(store: Store, cfg: Config, session_id: str, transcript_path: str | None,
                          agent: str | None = None) -> str | None:
    """SessionStart(source=compact): add the map-selected context next to the compact summary.
    The visible conversation stays on screen; only Claude's context was replaced."""
    if not cfg.restore_on_compact:
        return None
    path = store.session_file(session_id, PRECOMPACT)
    note = store.read_json(path, {})
    store.p(path).unlink(missing_ok=True)
    pending = _take_reset(store, session_id, agent or agent_of(transcript_path), compact=True)
    entries = read_new(transcript_path, 0)[0] if transcript_path and Path(transcript_path).exists() else []
    recent = _pending_turns(store, session_id, transcript_path, note.get("end", 0))
    focus = (pending or {}).get("focus")
    query = (pending or {}).get("query") or last_real_prompt(entries)
    restore = store.session_file(session_id, RESTORE_FILE)
    preamble = MINIMAL_PREAMBLE.format(cx=ctxmage_cmd()) if cfg.compact_summary == "minimal" else ""
    text, meta = rehydration_text(store, cfg, focus=focus, query=query, budget=(pending or {}).get("budget"),
                                  recent=recent, restore=restore, preamble=preamble)
    full, fmeta = rehydration_text(store, replace(cfg, rehydrate_max_chars=40_000),
                                   focus=focus, query=query, budget=cfg.restore_file_budget, recent=recent)
    store._atomic_write(restore, full)
    store._atomic_write(RESTORE_FILE, full)  # latest restore for older clients
    meta["file_chars"] = fmeta["chars"]
    store.append_jsonl("ledger.jsonl", {"at": time.time(), "kind": "rehydrate", "mode": "compact",
                                        "session": session_id, "transcript_path": transcript_path,
                                        "from_session": session_id, "from_transcript": transcript_path,
                                        "entry_index": len(entries), "trigger": note.get("trigger"),
                                        "ctx_before": note.get("ctx_before", 0),
                                        "compact_summary": cfg.compact_summary, **meta})
    return text


# ---- nudge + stats ---------------------------------------------------------

def tail_entries(path: str, max_bytes: int = 400_000) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    start = max(0, p.stat().st_size - max_bytes)
    entries, _ = read_new(p, start)
    return entries


def latest_call(path: str):
    """At compaction, a single tool result may push usage outside the normal tail."""
    for call in reversed(api_calls(tail_entries(path))):
        if not call.sidechain and call.context_tokens:
            return call
    last = None
    for entry, _ in stream_entries(path):
        for call in api_calls([entry]):
            if not call.sidechain and call.context_tokens:
                last = call
    return last


def first_input(path: Path) -> tuple[int, bool]:
    """First main input and whether it is usable for fitting a global window.

    A paste, attachment or resumed summary can dominate the initial request.
    Retain its usage for session accounting, but exclude it from fitting.
    """
    prompt_chars = 0
    reliable = True
    for entry, _ in stream_entries(path):
        if entry.get("type") == "user" and not entry.get("isSidechain"):
            content = (entry.get("message") or {}).get("content", "")
            prompt_chars += len(content) if isinstance(content, str) else len(json.dumps(content))
            attachments = isinstance(content, list) and any(
                not isinstance(block, dict) or block.get("type") != "text" for block in content)
            if attachments or entry.get("isCompactSummary") or prompt_chars > 16_000:
                reliable = False
        for call in api_calls([entry]):
            if not call.sidechain and call.context_tokens:
                return call.context_tokens, reliable
    return 0, False


def session_base(store: Store, session_id: str, transcript_path: str, *, fitting=False) -> int:
    """Cache the first input separately from the decision to use it for fitting."""
    path = store.session_file(session_id, "first_input.json")
    base = store.read_json(path)
    if not isinstance(base, list):
        tokens, reliable = first_input(Path(transcript_path))
        if not tokens:
            return 0
        base = [tokens, reliable]
        store.write_json(path, base)
    return base[0] if base[1] or not fitting else 0


def should_build(store: Store, cfg: Config, session_id: str, transcript_path: str) -> tuple[bool, int]:
    """Stop hook gate: build only once the conversation is big enough that a restore could pay off.

    A session that never passes `build_min_tokens` (conversation tokens above the fixed base) never
    restores, so building its map is pure overhead. Once a session has been built it keeps building
    every turn, even after a compact shrinks it. The paths that need a current map (PreCompact,
    /ctxmage:map-reset) build unconditionally and catch up from the start of the transcript.
    Returns (build?, conversation tokens; -1 when the check was skipped)."""
    if cfg.build_min_tokens <= 0:
        return True, -1
    if session_id in (store.read_json("cursors.json", {}) or {}):
        return True, -1
    ctx = last_context_tokens(tail_entries(transcript_path))
    base = session_base(store, session_id, transcript_path) if ctx else 0
    convo = max(0, ctx - base)
    return convo >= cfg.build_min_tokens, convo


def nudge(store: Store, cfg: Config, session_id: str, transcript_path: str) -> str | None:
    ctx = last_context_tokens(tail_entries(transcript_path))
    base = session_base(store, session_id, transcript_path) if ctx else 0
    convo = ctx - base  # only the conversation part can be swapped for the map
    if convo < cfg.nudge_threshold:
        return None
    path = store.session_file(session_id, "nudged.json")
    level = convo // cfg.nudge_threshold
    if store.read_json(path, 0) >= level:
        return None
    store.write_json(path, level)
    n = len(store.load_map().nodes)
    if agent_of(transcript_path) == "codex":
        return (f"ctxmage: this thread is ~{convo // 1000}k tokens (plus ~{base // 1000}k fixed). The map "
                f"({n} nodes) can replace it with ~{max(1, cfg.rehydrate_budget // 1000)}k: ask Codex to "
                f"\"reset the context map\" (ctxmage skill), then start a new thread here (it opens with the map), or run "
                f"/compact (ctxmage restores the map when Codex continues).")
    return (f"ctxmage: this conversation is ~{convo // 1000}k tokens (plus ~{base // 1000}k fixed). The map "
            f"({n} nodes) can replace it with ~{max(1, cfg.rehydrate_budget // 1000)}k: "
            f"run /compact (your conversation stays on screen; ctxmage restores the map after it), "
            f"or lower Auto-compact so it happens on its own.")


def session_stats(store: Store, cfg: Config, session_id: str, transcript_path: str) -> dict:
    entries, _ = read_new(transcript_path, 0)
    calls = api_calls(entries)
    tot = {"calls": len(calls), "sidechain_calls": sum(c.sidechain for c in calls),
           "input": 0, "cache_read": 0, "cache_write": 0, "output": 0, "usd": 0.0}
    for c in calls:
        tot["input"] += c.input_tokens
        tot["cache_read"] += c.cache_read_input_tokens
        tot["cache_write"] += c.cache_creation_input_tokens
        tot["output"] += c.output_tokens
        tot["usd"] += PRICING.cost(c.model or cfg.main_model, input_tokens=c.input_tokens,
                                   cache_read=c.cache_read_input_tokens,
                                   cache_write=c.cache_creation_input_tokens,
                                   cache_write_1h=c.cache_write_1h, output_tokens=c.output_tokens) or 0.0
    ledger = store.read_jsonl("ledger.jsonl")
    build = [r for r in ledger if r.get("kind") == "build" and r.get("session") == session_id]
    tot["map_build_calls"] = len(build)
    tot["map_build_usd"] = sum(r.get("usd") or 0 for r in build)
    tot["last_context"] = last_context_tokens(entries)
    return tot


def search(store: Store, cfg: Config, query: str, budget: int = 1500) -> str:
    cmap = store.load_map()
    return backend_for(cfg).select(cmap, query, budget, []).text


__all__ = ["Turn", "build", "compact_instructions", "consume_pending", "nudge", "open_store",
           "rehydration_text", "request_reset", "search", "session_stats"]

"""Incremental reader for Claude Code transcript JSONL (Codex rollouts: see transcript_codex).

The format is undocumented, so this is defensive. Observed (Claude Code 2026-11):
- `type: "user"` entries with `message.content` = str | [blocks]; tool results come back as
  user entries whose blocks are `tool_result`.
- `type: "assistant"` entries carry ONE content block each; several entries share a
  `message.id` and repeat the same `usage`, so usage must be deduped by message id.
- `isSidechain: true` marks subagent traffic (excluded from turns, but its usage is billed).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

FILE_TOOLS = {"Read": "file_path", "Edit": "file_path", "Write": "file_path",
              "NotebookEdit": "notebook_path", "MultiEdit": "file_path"}
MAX_USER = 2000
MAX_ASSISTANT = 3000
MAX_TOOL_INPUT = 160
RESULT_EXCERPT = 1500      # head + tail of each tool result the builder sees
MAX_SEGMENT = 12000        # chars of (clipped) events per builder call
RAW_CAP = 20000            # events keep this much raw text; clipping happens at render time
DOC_EXCERPT = 3000         # docs the assistant wrote (results tables, plans)
EVIDENCE_RESULT = 6000     # result/doc/input excerpt kept in the evidence store (segments.jsonl)
INPUT_EXCERPT = 600        # long tool inputs (scripts, briefs, code edits) as the builder sees them
# tool inputs that carry no knowledge of their own (paths, patterns, plan checkboxes)
INPUT_SKIP = {"Read", "Glob", "Grep", "LS", "NotebookRead", "TodoWrite", "ToolSearch",
              "mcp__ccd_turn__update_plan", "mcp__ccd_turn__wrap_up"}


def stream_entries(path: str | Path, offset: int = 0):
    """Yield complete JSONL records and their end offsets, one record at a time."""
    try:
        fh = open(path, "rb")
    except FileNotFoundError:
        return
    with fh:
        fh.seek(offset)
        for line in fh:
            if not line.endswith(b"\n"):
                break
            try:
                entry = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(entry, dict):
                yield entry, fh.tell()


def read_new(path: str | Path, offset: int = 0, *, stop: int | None = None,
             positions: list[int] | None = None, digest=None) -> tuple[list[dict], int]:
    """Parse complete lines after byte `offset`. Returns (entries, new_offset).
    A trailing partial line is left for the next call. If the file shrank, start over."""
    p = Path(path)
    if not p.exists():
        return [], offset
    size = p.stat().st_size
    if size < offset:
        offset = 0
    with open(p, "rb") as fh:
        fh.seek(offset)
        data = fh.read() if stop is None else fh.read(max(0, stop - offset))
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    if digest is not None:
        digest.update(memoryview(data)[:end + 1])
    entries = []
    position = offset
    for line in data[: end + 1].splitlines(keepends=True):
        start = position
        position += len(line)
        try:
            entries.append(json.loads(line))
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if positions is not None:
            positions.append(start)
    return entries, offset + end + 1


def _blocks(entry: dict) -> list[dict]:
    c = (entry.get("message") or {}).get("content")
    if isinstance(c, str):
        return [{"type": "text", "text": c}]
    return [b for b in c if isinstance(b, dict)] if isinstance(c, list) else []


def _clip(s: str, n: int) -> str:
    s = s.strip()
    if len(s) <= n:
        return s
    h = n * 2 // 3
    return s[:h] + f"\n…[{len(s) - n} chars cut]…\n" + s[-(n - h):]


_NOISE = re.compile(r"<(system-reminder|local-command-stdout|command-name|command-message|"
                    r"command-args)[^>]*>.*?</\1>", re.S)


def user_text(entry: dict) -> str | None:
    """The human prompt text of a user entry, or None if it is a tool result / meta entry."""
    if entry.get("type") != "user" or entry.get("isSidechain") or entry.get("isMeta"):
        return None
    origin = entry.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
        return None  # task notifications, side-session events, other harness-injected turns
    if entry.get("promptSource") == "system":
        return None
    blocks = _blocks(entry)
    if any(b.get("type") == "tool_result" for b in blocks):
        return None
    text = "\n".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    text = _NOISE.sub("", text).strip()
    return text or None


@dataclass
class Turn:
    user: str
    assistant: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)      # "Bash: pytest -q", "Edit: src/x.py"
    files: list[str] = field(default_factory=list)
    errors: int = 0
    uuids: list[str] = field(default_factory=list)
    answers: list[str] = field(default_factory=list)    # user replies via AskUserQuestion / plan approval
    events: list[tuple[str, str, str | None]] = field(default_factory=list)  # ordered (kind, text, file)
    part: tuple[int, int] = (1, 1)
    continuation: bool = False

    def parts(self, max_chars: int = MAX_SEGMENT) -> list["Turn"]:
        """Split a long turn into ordered segments of <= max_chars (assistant text, tool calls,
        tool-result excerpts, user answers), so a prompt that drove hours of work gets one
        builder call per segment instead of being clipped to a few thousand characters."""
        size = sum(_ev_len(ev) for ev in self.events)
        if size <= max_chars or not self.events:
            return [self]
        chunks: list[list] = [[]]
        used = 0
        for ev in self.events:
            n = _ev_len(ev)
            if used and used + n > max_chars:
                chunks.append([])
                used = 0
            chunks[-1].append(ev)
            used += n
        out = []
        for i, evs in enumerate(chunks, 1):
            t = Turn(user=self.user if i == 1 else f"(same request, continued) {_clip(self.user, 300)}",
                     errors=self.errors if i == len(chunks) else 0, uuids=self.uuids[:1],
                     part=(i, len(chunks)), continuation=self.continuation)
            for kind, text, f in evs:
                if kind == "text":
                    t.assistant.append(text)
                elif kind == "answer":
                    t.answers.append(text)
                elif kind == "tool":
                    t.tools.append(text)
                    if f and f not in t.files:
                        t.files.append(f)
            t.events = evs
            out.append(t)
        return out

    def render(self, result_cap: int = RESULT_EXCERPT, doc_cap: int = DOC_EXCERPT,
               input_cap: int = INPUT_EXCERPT) -> str:
        """Builder view by default; the evidence store renders the same turn with larger caps."""
        parts = [f"USER: {_clip(self.user, MAX_USER)}"]
        if self.part[1] > 1:
            parts.append(f"(segment {self.part[0]} of {self.part[1]} of one long turn)")
        if self.events:  # ordered log: what was said, run, and what came back
            label = {"text": "ASSISTANT: ", "tool": "-> ", "input": "   input: ", "result": "   <- ",
                     "doc": "   <- wrote: ", "answer": "USER DECISION: "}
            caps = {"text": MAX_ASSISTANT, "result": result_cap, "doc": doc_cap, "answer": 1200,
                    "input": input_cap}
            for kind, text, _ in self.events:
                parts.append(label[kind] + (_clip(text, caps[kind]) if kind in caps else text))
            if self.errors:
                parts.append(f"TOOL ERRORS: {self.errors}")
            return "\n".join(parts)
        if self.answers:
            parts.append("USER DECISIONS: " + _clip("\n".join(self.answers), MAX_USER))
        if self.tools:
            parts.append("TOOLS: " + "; ".join(self.tools[:40])
                         + (f" (+{len(self.tools) - 40} more)" if len(self.tools) > 40 else ""))
        if self.errors:
            parts.append(f"TOOL ERRORS: {self.errors}")
        if self.assistant:
            parts.append("ASSISTANT: " + _clip("\n".join(self.assistant), MAX_ASSISTANT))
        return "\n".join(parts)


def _tool_brief(name: str, inp: dict) -> tuple[str, str | None]:
    f = inp.get(FILE_TOOLS.get(name, ""), None) if name in FILE_TOOLS else None
    if f:
        return f"{name}: {f}", f
    for k in ("command", "pattern", "query", "url", "description", "prompt", "skill"):
        if isinstance(inp.get(k), str):
            return f"{name}: {inp[k][:MAX_TOOL_INPUT]}", None
    return name, None


def extract_turns(entries: list[dict], pending: Turn | None = None) -> tuple[list[Turn], Turn | None]:
    """Group entries into turns (a human prompt and everything until the next one).
    `pending` continues a turn started in a previous batch. The last turn is returned
    separately as still-open; callers build it once the Stop hook fires."""
    from . import transcript_codex
    if transcript_codex.is_codex(entries):
        return transcript_codex.extract_turns(entries, pending)
    turns: list[Turn] = []
    cur = pending
    asks: set[str] = set()  # tool_use ids whose result is a user decision
    tool_names: dict[str, str] = {}
    for e in entries:
        if e.get("isSidechain"):
            continue
        ut = user_text(e)
        if ut is not None:
            if cur is not None:
                turns.append(cur)
            cur = Turn(user=ut, uuids=[e.get("uuid", "")])
            continue
        if cur is None:
            continue
        if e.get("type") == "assistant":
            for b in _blocks(e):
                if b.get("type") == "text" and b.get("text", "").strip():
                    cur.assistant.append(b["text"])
                    cur.events.append(("text", b["text"], None))
                elif b.get("type") == "tool_use":
                    if b.get("name") in DECISION_TOOLS and b.get("id"):
                        asks.add(b["id"])
                    if b.get("id"):
                        tool_names[b["id"]] = b.get("name", "?")
                    brief, f = _tool_brief(b.get("name", "?"), b.get("input") or {})
                    cur.tools.append(brief)
                    cur.events.append(("tool", brief, f))
                    if f and f not in cur.files:
                        cur.files.append(f)
                    written = _doc_write(b.get("name", ""), b.get("input") or {}, f)
                    if written:  # results, plans and decisions Claude writes into docs
                        cur.events.append(("doc", written[:RAW_CAP], None))
                    else:  # scripts, heredocs, briefs and code edits: knowledge lives in the input
                        full = _tool_input_text(b.get("name", ""), b.get("input") or {}, f)
                        if full:
                            cur.events.append(("input", full[:RAW_CAP], f))
            if e.get("uuid"):
                cur.uuids.append(e["uuid"])
        elif e.get("type") == "user":
            for b in _blocks(e):
                if b.get("type") != "tool_result":
                    continue
                cur.errors += 1 if b.get("is_error") else 0
                if b.get("tool_use_id") in asks:
                    txt = _result_text(b)
                    if txt:
                        cur.answers.append(_clip(txt, 1200))
                        cur.events.append(("answer", _clip(txt, 1200), None))
                elif tool_names.get(b.get("tool_use_id")) not in RESULT_SKIP:
                    # results, measurements, errors and subagent reports live here
                    txt = _result_text(b)
                    if txt:
                        err = "ERROR " if b.get("is_error") else ""
                        cur.events.append(("result", err + re.sub(r"\n{3,}", "\n\n", txt)[:RAW_CAP], None))
    return turns, cur


DECISION_TOOLS = {"AskUserQuestion", "ExitPlanMode"}
DOC_SUFFIXES = (".md", ".txt", ".rst", ".markdown")


def _ev_len(ev) -> int:
    cap = {"text": MAX_ASSISTANT, "result": RESULT_EXCERPT, "doc": DOC_EXCERPT, "answer": 1200,
           "input": INPUT_EXCERPT}.get(ev[0])
    return min(len(ev[1]), cap + 40) if cap else len(ev[1])


def _tool_input_text(name: str, inp: dict, path: str | None) -> str:
    """The full input of a tool call when the one-line brief would cut it: long commands and
    heredocs, subagent and session briefs, and code edits (what changed, not just which file)."""
    if name in INPUT_SKIP or not inp:
        return ""
    txt = ""
    if name == "Edit":
        txt = f"{path}\n- {inp.get('old_string', '')}\n+ {inp.get('new_string', '')}"
    elif name == "MultiEdit":
        txt = f"{path}\n" + "\n".join(f"- {e.get('old_string', '')}\n+ {e.get('new_string', '')}"
                                     for e in inp.get("edits") or [] if isinstance(e, dict))
    elif name == "Write":
        txt = f"{path}\n{inp.get('content', '')}"
    elif name == "NotebookEdit":
        txt = f"{path}\n{inp.get('new_source', '')}"
    if name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
        return txt   # what changed matters even when it is short
    else:
        strs = [v for v in inp.values() if isinstance(v, str)]
        txt = "\n".join(strs) if strs and len(strs) == len(inp) else json.dumps(inp, ensure_ascii=False)
    return txt if len(txt) > MAX_TOOL_INPUT else ""


def _doc_write(name: str, inp: dict, path: str | None) -> str:
    """Text written into a prose document by Write/Edit (code edits are left to the repo)."""
    if name not in ("Write", "Edit", "MultiEdit") or not path or not path.lower().endswith(DOC_SUFFIXES):
        return ""
    if name == "Write":
        return inp.get("content") or ""
    if name == "Edit":
        return inp.get("new_string") or ""
    return "\n".join(ed.get("new_string", "") for ed in inp.get("edits") or [] if isinstance(ed, dict))
# file contents and search hits are recoverable from the repo; everything else is kept
RESULT_SKIP = {"Read", "Glob", "Grep", "LS", "NotebookRead", "Write", "Edit", "MultiEdit", "TodoWrite",
               "ToolSearch", "mcp__ccd_turn__update_plan"}


def _result_text(block: dict) -> str:
    c = block.get("content")
    if isinstance(c, str):
        return c.strip()
    if isinstance(c, list):
        return "\n".join(x.get("text", "") for x in c if isinstance(x, dict)).strip()
    return ""


# ---- usage ---------------------------------------------------------------

USAGE_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")


@dataclass
class Call:
    message_id: str
    model: str
    sidechain: bool
    input_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_write_1h: int = 0
    output_tokens: int = 0
    timestamp: str = ""

    @property
    def context_tokens(self) -> int:
        return self.input_tokens + self.cache_read_input_tokens + self.cache_creation_input_tokens


def api_calls(entries: list[dict]) -> list[Call]:
    """One Call per billed API message (deduped by message.id; last seen usage wins)."""
    from . import transcript_codex
    if transcript_codex.is_codex(entries):
        return transcript_codex.api_calls(entries)
    calls: dict[str, Call] = {}
    for e in entries:
        if e.get("type") != "assistant":
            continue
        m = e.get("message") or {}
        u = m.get("usage")
        mid = m.get("id") or e.get("requestId") or e.get("uuid")
        if not u or not mid or m.get("model") == "<synthetic>":
            continue  # <synthetic> = harness-made placeholder (interrupt/error), not a billed call
        c = Call(mid, m.get("model", ""), bool(e.get("isSidechain")), timestamp=e.get("timestamp", ""))
        for k in USAGE_KEYS:
            setattr(c, k, int(u.get(k) or 0))
        c.cache_write_1h = int((u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0)
        calls[mid] = c
    return list(calls.values())


def last_context_tokens(entries: list[dict]) -> int:
    """Size of the main-chain context at the latest API call (what the next call re-sends)."""
    main = [c for c in api_calls(entries) if not c.sidechain]
    return main[-1].context_tokens if main else 0

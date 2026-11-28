"""Reader for OpenAI Codex rollout JSONL (~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl).

Codex is what the VS Code "Codex" extension runs. The format is undocumented too; observed
(codex-cli 0.171, 2026-11), one JSON object per line: {"timestamp", "type", "payload"}.
- type "response_item": the model-visible history. payload.type is
  - "message" (role user | assistant | developer; content [{type: input_text|output_text, text}]).
    User-role messages also carry harness context (<environment_context>, AGENTS.md, skills);
    the IDE prepends "# Context from my IDE setup: ... ## My request for Codex:" to real prompts.
  - "function_call" (name, arguments = JSON string, call_id) / "function_call_output" (call_id, output)
  - "custom_tool_call" (name, input = raw string, call_id) / "custom_tool_call_output". apply_patch
    sends the patch as input; code mode ("exec") sends JS that calls tools.exec_command({cmd: ...}).
  - "reasoning" (encrypted; ignored)
- type "event_msg": UI events (item_completed, token_count, task_started, task_complete, ...).
- type "token_usage_record": one per API response (response_id, usage). Older rollouts only have
  event_msg token_count with info.last_token_usage.
- type "turn_context": per-turn settings including model and cwd.
OpenAI usage counts cached tokens inside input_tokens; Calls split them so context math matches.
"""

from __future__ import annotations

import json
import re

from .transcript import (DOC_SUFFIXES, MAX_TOOL_INPUT, RAW_CAP, Call, Turn)

CODEX_TYPES = {"session_meta", "response_item", "event_msg", "turn_context", "token_usage_record",
               "world_state", "compacted"}

# shell commands whose output is recoverable from the repo (Claude's Read/Grep/Glob equivalents)
_READ_CMD = re.compile(r"^\s*(?:cd [^;&]+(?:&&|;)\s*)?(sed -n|cat|nl|head|tail|rg|grep|ls|find|fd|wc|"
                       r"git (?:status|diff|log|show)|tree)\b")
_PATCH_FILE = re.compile(r"^\*\*\* (Add|Update|Delete) File: (.+)$", re.M)
_JS_CMD = re.compile(r"""\bcmd\s*:\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`[^`]*`)""")
_IDE_REQUEST = "## My request for Codex:"


def is_codex(entries: list[dict]) -> bool:
    for e in entries[:50]:
        if isinstance(e, dict) and "payload" in e and e.get("type") in CODEX_TYPES:
            return True
    return False


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("text"))
    return ""


def user_prompt(payload: dict) -> str | None:
    """The human prompt of a user-role message, or None for harness-injected context."""
    if payload.get("type") != "message" or payload.get("role") != "user":
        return None
    text = _text(payload.get("content")).strip()
    if not text:
        return None
    if _IDE_REQUEST in text:  # VS Code: drop the active-file / open-tabs preamble
        return text.split(_IDE_REQUEST, 1)[1].strip() or None
    if text.startswith("<") and re.match(r"^<([a-z_\-]+)[^>]*>.*</\1>\s*$", text, re.S):
        return None  # <environment_context>, <user_instructions>, <turn_aborted>, skill bodies ...
    if text.startswith(("# AGENTS.md instructions", "<skill", "<user_shell_command")):
        return None
    return text


def _unquote_js(s: str) -> str:
    if s[0] == "`":
        return s[1:-1]
    if s[0] == "'":
        s = '"' + s[1:-1].replace('\\"', '"').replace('"', '\\"') + '"'
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return s[1:-1]


def _call(payload: dict) -> tuple[str, str, dict | str]:
    """(kind, name, input) for a function/custom tool call. kind: shell | patch | other."""
    name = payload.get("name", "?")
    if payload.get("type") == "function_call":
        try:
            args = json.loads(payload.get("arguments") or "{}")
        except json.JSONDecodeError:
            args = {"arguments": payload.get("arguments")}
        if name in ("exec_command", "shell", "local_shell", "container.exec"):
            cmd = args.get("cmd") or args.get("command")
            if isinstance(cmd, list):
                cmd = cmd[-1] if len(cmd) >= 3 and cmd[1] in ("-lc", "-c") else " ".join(map(str, cmd))
            return "shell", name, {"command": str(cmd or "")}
        if name == "apply_patch":
            return "patch", name, args.get("input") or args.get("patch") or ""
        return "other", name, args
    inp = payload.get("input") or ""
    if name == "apply_patch":
        return "patch", name, inp
    if name == "exec":  # code mode: JS orchestrating tools
        cmds = [_unquote_js(m) for m in _JS_CMD.findall(inp)]
        if cmds and "apply_patch" not in inp:
            return "shell", name, {"command": " && ".join(cmds), "script": inp}
        if "apply_patch" in inp and "*** Begin Patch" in inp:
            return "patch", name, inp[inp.index("*** Begin Patch"):]
    return "other", name, {"input": inp}


def _output_text(payload: dict) -> str:
    out = payload.get("output")
    if isinstance(out, dict):
        out = out.get("content") or out.get("output") or json.dumps(out)
    txt = _text(out) if not isinstance(out, str) else out
    # code mode wraps results as JSON: {"exit_code":..,"output":"..."}
    parts = []
    for line in txt.splitlines():
        s = line.strip()
        if s.startswith("{") and '"output"' in s:
            try:
                parts.append(str(json.loads(s).get("output", "")))
                continue
            except json.JSONDecodeError:
                pass
        parts.append(line)
    txt = "\n".join(parts)
    # exec_command header: "Chunk ID / Wall time / Process exited with code N / ... / Output:"
    if "\nOutput:\n" in txt[:400]:
        head, body = txt.split("\nOutput:\n", 1)
        code = re.search(r"exited with code (\d+)", head)
        txt = (f"(exit {code.group(1)}) " if code and code.group(1) != "0" else "") + body
    return txt.strip()


def _is_error(payload: dict, txt: str) -> bool:
    out = payload.get("output")
    if isinstance(out, dict) and out.get("success") is False:
        return True
    return bool(re.match(r"\(exit [1-9]\d*\)", txt))


def _patch_events(patch: str) -> tuple[list[str], str, str]:
    """(files, code edit text, prose added to docs)."""
    files = [m.group(2).strip() for m in _PATCH_FILE.finditer(patch)]
    docs = []
    for block in re.split(r"(?=^\*\*\* (?:Add|Update|Delete) File: )", patch, flags=re.M):
        m = _PATCH_FILE.match(block)
        if m and m.group(2).strip().lower().endswith(DOC_SUFFIXES):
            docs.append("\n".join(l[1:] for l in block.splitlines() if l.startswith("+")))
    return files, patch, "\n".join(d for d in docs if d.strip())


def extract_turns(entries: list[dict], pending: Turn | None = None) -> tuple[list[Turn], Turn | None]:
    turns: list[Turn] = []
    cur = pending
    calls: dict[str, tuple[str, str]] = {}  # call_id -> (kind, command)
    for e in entries:
        if e.get("type") != "response_item":
            continue
        p = e.get("payload") or {}
        t = p.get("type")
        if t == "message" and p.get("role") == "user":
            ut = user_prompt(p)
            if ut is not None:
                if cur is not None:
                    turns.append(cur)
                cur = Turn(user=ut, uuids=[p.get("id") or e.get("timestamp", "")])
            continue
        if cur is None:
            continue
        if t == "message" and p.get("role") == "assistant":
            txt = _text(p.get("content")).strip()
            if txt:
                cur.assistant.append(txt)
                cur.events.append(("text", txt, None))
            if p.get("id"):
                cur.uuids.append(p["id"])
        elif t in ("function_call", "custom_tool_call", "local_shell_call"):
            kind, name, inp = _call(p) if t != "local_shell_call" else \
                ("shell", "local_shell", {"command": " ".join((p.get("action") or {}).get("command") or [])})
            cid = p.get("call_id") or p.get("id") or ""
            if kind == "shell":
                cmd = inp["command"]
                brief = f"Bash: {cmd[:MAX_TOOL_INPUT]}"
                cur.tools.append(brief)
                cur.events.append(("tool", brief, None))
                long_in = inp.get("script") or cmd
                if len(long_in) > MAX_TOOL_INPUT:
                    cur.events.append(("input", long_in[:RAW_CAP], None))
                calls[cid] = ("read" if _READ_CMD.match(cmd) else "shell", cmd)
            elif kind == "patch":
                files, edit, doc = _patch_events(inp if isinstance(inp, str) else json.dumps(inp))
                for f in files or ["?"]:
                    brief = f"Edit: {f}"
                    cur.tools.append(brief)
                    cur.events.append(("tool", brief, f if f != "?" else None))
                    if f != "?" and f not in cur.files:
                        cur.files.append(f)
                if doc:
                    cur.events.append(("doc", doc[:RAW_CAP], None))
                else:
                    cur.events.append(("input", edit[:RAW_CAP], files[0] if files else None))
                calls[cid] = ("patch", "")
            else:
                brief = name
                for k in ("query", "url", "prompt", "description", "input"):
                    if isinstance(inp, dict) and isinstance(inp.get(k), str):
                        brief = f"{name}: {inp[k][:MAX_TOOL_INPUT]}"
                        break
                cur.tools.append(brief)
                cur.events.append(("tool", brief, None))
                full = json.dumps(inp, ensure_ascii=False) if isinstance(inp, dict) else str(inp)
                if len(full) > MAX_TOOL_INPUT:
                    cur.events.append(("input", full[:RAW_CAP], None))
                calls[cid] = ("other", "")
        elif t in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
            kind = calls.get(p.get("call_id") or "", ("other", ""))[0]
            txt = _output_text(p)
            err = _is_error(p, txt)
            cur.errors += 1 if err else 0
            if kind in ("read", "patch") and not err:
                continue  # file contents and patch acks are recoverable from the repo
            if txt:
                cur.events.append(("result", ("ERROR " if err else "")
                                   + re.sub(r"\n{3,}", "\n\n", txt)[:RAW_CAP], None))
    return turns, cur


def api_calls(entries: list[dict]) -> list[Call]:
    """One Call per model response. token_usage_record is keyed by response_id; older rollouts
    only have token_count events, deduped by their running total."""
    model = ""
    calls: dict[str, Call] = {}
    fallback: list[Call] = []
    last_total = None
    for e in entries:
        p = e.get("payload") or {}
        if e.get("type") == "turn_context":
            model = p.get("model") or model
            continue
        u, key = None, None
        if e.get("type") == "token_usage_record":
            u, key = p.get("usage"), p.get("response_id")
        elif e.get("type") == "event_msg" and p.get("type") == "token_count" and not calls:
            info = p.get("info") or {}
            tot = json.dumps(info.get("total_token_usage"), sort_keys=True)
            if tot == last_total:
                continue
            last_total, u = tot, info.get("last_token_usage")
        if not u:
            continue
        cached = int(u.get("cached_input_tokens") or 0)
        write = int(u.get("cache_write_input_tokens") or 0)
        c = Call(key or f"tc{len(fallback)}", f"openai:{model}" if model else "", False,
                 input_tokens=max(0, int(u.get("input_tokens") or 0) - cached - write),
                 cache_read_input_tokens=cached, cache_creation_input_tokens=write,
                 output_tokens=int(u.get("output_tokens") or 0), timestamp=e.get("timestamp", ""))
        if key:
            calls[key] = c
        else:
            fallback.append(c)
    return list(calls.values()) or fallback

"""The auto-compact window ctxmage sets must fit the fixed context, or Claude Code thrashes.

The fixed context (system prompt, tool list, plugins, connectors, CLAUDE.md) is re-sent on every
request and compaction can't shrink it. A reported setup had ~275K of it; ctxmage's 200K window
makes Claude Code compact at ~167K, so every compaction left the context over the line and Claude
Code gave up with "Autocompact is thrashing".

`ClaudeCode` below models just enough of Claude Code to show that: the window is read from the
settings ctxmage's setup wrote, when the session starts; compaction fires at window - 33K; it
replaces the conversation with a summary; and three compactions in a row that leave the context
over the line are a thrash. ctxmage's real hooks run at each step (PreCompact, PostCompact,
UserPromptSubmit), so a PreCompact block ({"decision": "block"}) and the restored text count.
"""
import io
import json
import sys

import pytest

from ctxmage import compact_point, hooks
from ctxmage.claude_setup import _claude_home, _configured

MODEL = "claude-opus-5-5"          # 1M context; Claude Code's own default window is 400K
LIMIT = 1_000_000
SUMMARY = 6_000                    # what a compaction summary leaves of the conversation
TURN = 20_000                      # conversation added per turn


class Thrash(Exception):
    pass


class ContextLimit(Exception):
    pass


def configure_claude():
    """What `ctxmage setup --agent claude` writes to settings.json (minus the plugin install)."""
    settings = _claude_home() / "settings.json"
    before = json.loads(settings.read_text()) if settings.exists() else {}
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps(_configured(before), indent=2))


class ClaudeCode:
    def __init__(self, project, fixed, monkeypatch, name="S1", live_reload=False, tools=0):
        self.project, self.fixed, self.mp, self.sid = project, fixed, monkeypatch, name
        # tool definitions connectors load on demand: not in the first call, dropped by every
        # compaction, and loaded straight back by the agent (as Claude Code 2.1.345 does)
        self.tools, self.loaded = tools, 0
        self.live_reload = live_reload
        self.path = project / f"{name}.jsonl"
        self.path.write_text("")
        self.entries, self.conv, self.n = [], 0, 0
        # read once, at session start: the docs don't say a running session picks up a new window
        self.trigger = compact_point.claude_trigger(MODEL, project, ours=-1)
        self.compactions = self.blocked = 0
        self.messages = []

    def _write(self, *entries):
        self.entries += entries
        with self.path.open("a") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")

    def _hook(self, event, **extra):
        self.mp.setattr(sys, "stdin", io.StringIO(json.dumps(
            {"cwd": str(self.project), "session_id": self.sid, "transcript_path": str(self.path),
             "hook_event_name": event, **extra})))
        out = io.StringIO()
        self.mp.setattr(sys, "stdout", out)
        hooks.main([event, "claude"])
        self.mp.setattr(sys, "stdout", sys.__stdout__)
        return out.getvalue()

    def _call(self, text, tool=None):
        self.n += 1
        context = self.fixed + self.loaded + self.conv
        if context >= LIMIT:
            raise ContextLimit(context)
        self._write({"type": "assistant", "uuid": f"{self.sid}-a{self.n}", "isSidechain": False,
                     "message": {"id": f"{self.sid}-m{self.n}", "model": MODEL,
                                 "content": [{"type": "text", "text": text}] + (
                                     [{"type": "tool_use", "id": f"{self.sid}-t{self.n}", "name": tool,
                                       "input": {"query": "connector tools"}}] if tool else []),
                                 "usage": {"input_tokens": 3, "cache_read_input_tokens": context - 1003,
                                           "cache_creation_input_tokens": 1000, "output_tokens": 300}}})

    def _compact_if_due(self):
        if self.live_reload:
            self.trigger = compact_point.claude_trigger(MODEL, self.project, ours=-1)
        in_a_row = 0
        while self.fixed + self.loaded + self.conv >= self.trigger:
            reactive = self.fixed + self.loaded + self.conv >= LIMIT - 20_000
            out = self._hook("PreCompact", trigger="auto", custom_instructions="")
            try:
                blocked = json.loads(out).get("decision") == "block"
            except ValueError:
                blocked = False
            if blocked:
                if reactive:            # the API already refused: blocking fails the request
                    raise ContextLimit(self.fixed + self.loaded + self.conv)
                self.blocked += 1
                return
            self.compactions += 1
            in_a_row += 1
            if in_a_row > 3:
                raise Thrash(f"{in_a_row - 1} compactions in a row left {self.fixed + self.loaded + self.conv:,} "
                             f"tokens, over the {self.trigger:,} trigger")
            self.conv = SUMMARY
            self._write({"type": "system", "subtype": "compact_boundary", "uuid": f"{self.sid}-b{self.n}"},
                        {"type": "user", "uuid": f"{self.sid}-s{self.n}", "isCompactSummary": True,
                         "message": {"role": "user", "content": "Summary of the conversation so far."}})
            self._hook("PostCompact", trigger="auto")
            self.loaded = 0
            self._call("(continuing after compaction)", tool="ToolSearch" if self.tools else None)
            if self.tools:                  # the agent searches for its tools again
                self.loaded = self.tools
                self._call("(tools loaded again)")

    def turn(self, i):
        self._write({"type": "user", "uuid": f"{self.sid}-u{i}",
                     "message": {"role": "user", "content": f"Step {i}: change module {i} and test it"}})
        restored = self._hook("UserPromptSubmit", prompt=f"Step {i}")
        self.conv += TURN + len(restored) // 4
        if self.tools and not self.loaded:
            self._call(f"Searching for the tools step {i} needs.", tool="ToolSearch")
            self.loaded = self.tools
        self._call(f"Changed module {i}; tests pass.")
        self.messages.append(restored)
        self._hook("Stop")
        self._compact_if_due()

    def run(self, turns):
        for i in range(1, turns + 1):
            self.turn(i)
        return self


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("CTXMAGE_BUILD_MIN_TOKENS", "0")
    monkeypatch.setattr(hooks.time, "sleep", lambda s: None)   # Stop waits for a lagging transcript
    monkeypatch.delenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", raising=False)
    p = tmp_path / "project"
    p.mkdir()
    return p


@pytest.mark.parametrize("live_reload", [False, True])
def test_heavy_fixed_context_never_thrashes(project, monkeypatch, live_reload):
    configure_claude()
    # 40 turns: past the model's 1M limit, where compaction must be allowed to run
    first = ClaudeCode(project, 275_000, monkeypatch, live_reload=live_reload).run(40)
    assert first.compactions >= 1
    # the next session starts with a window that leaves real room for the conversation
    second = ClaudeCode(project, 275_000, monkeypatch, name="S2")
    assert second.trigger >= 275_000 + 100_000
    second.run(30)
    assert second.blocked == 0 and second.compactions >= 1


def test_the_user_is_told_once_what_the_fixed_context_is(project, monkeypatch):
    configure_claude()
    session = ClaudeCode(project, 275_000, monkeypatch).run(10)
    told = [m for m in session.messages if "with every request" in m]
    assert len(told) == 1
    assert "about 295K tokens" in told[0] and "raised from 200K to 500K" in told[0]


def test_setup_sizes_the_window_from_recent_sessions(project, monkeypatch):
    configure_claude()
    assert compact_point.claude_trigger(MODEL, project, ours=-1) == 167_000
    ClaudeCode(project, 275_000, monkeypatch)   # a recorded session...
    log = _claude_home() / "projects" / "p" / "old.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text((project / "S1.jsonl").read_text() + json.dumps(
        {"type": "assistant", "uuid": "a", "message": {"id": "m", "model": MODEL, "content": [],
         "usage": {"input_tokens": 1, "cache_read_input_tokens": 280_000, "output_tokens": 1}}}) + "\n")
    from ctxmage.claude_setup import save_setup_state
    save_setup_state({})
    (_claude_home() / "settings.json").unlink()
    configure_claude()                           # ...is seen by a fresh setup
    assert compact_point.claude_trigger(MODEL, project, ours=-1) == 450_000 - 33_000


def test_a_window_the_user_chose_is_never_raised(project, monkeypatch):
    configure_claude()
    settings = _claude_home() / "settings.json"
    data = json.loads(settings.read_text())
    data["modelSettings"] = {MODEL: {"autoCompactWindow": 200_000}}   # what /autocompact writes
    settings.write_text(json.dumps(data))
    session = ClaudeCode(project, 275_000, monkeypatch).run(12)
    assert json.loads(settings.read_text())["modelSettings"] == {MODEL: {"autoCompactWindow": 200_000}}
    assert session.blocked >= 1                  # still no thrash: useless compactions are skipped
    assert not any("raised" in m for m in session.messages)


def test_typical_fixed_context_keeps_the_200k_window(project, monkeypatch):
    configure_claude()
    session = ClaudeCode(project, 70_000, monkeypatch).run(30)
    assert session.trigger == 200_000 - 33_000
    assert session.compactions >= 3 and session.blocked == 0


def test_tools_loaded_on_demand_never_thrash(project, monkeypatch):
    """The reported loop: a ~123K first call, connector tools loaded on demand take the context to
    ~275K, the fitted window compacts below that, and each compaction drops the tools, which the
    agent loads straight back. Reproduced with Claude Code 2.1.345 and a fake connector."""
    configure_claude()
    first = ClaudeCode(project, 100_000, monkeypatch, tools=170_000)
    assert first.trigger < 100_000 + 170_000 + SUMMARY        # the window ctxmage fits from the first call
    first.run(30)                                              # no Thrash raised
    assert first.compactions >= 1 and first.blocked >= 1
    told = [m for m in first.messages if "loaded straight back" in m]
    assert len(told) == 1 and "raised from" in told[0]
    second = ClaudeCode(project, 100_000, monkeypatch, name="S2", tools=170_000)
    assert second.trigger >= 100_000 + 170_000 + SUMMARY + 40_000
    second.run(20)
    assert second.blocked == 0


def test_compactions_far_apart_are_not_a_rebound(project, monkeypatch):
    configure_claude()
    session = ClaudeCode(project, 70_000, monkeypatch).run(30)
    from ctxmage.store import Store
    assert session.compactions >= 3 and session.blocked == 0
    assert not any("loaded straight back" in m for m in session.messages)


def test_a_rebound_floor_lapses_once_the_context_is_below_it(tmp_path):
    from ctxmage import claude_fit
    from ctxmage.store import Store
    store, t = Store(tmp_path / "p"), tmp_path / "t.jsonl"
    call = lambda n, ctx: {"type": "assistant", "uuid": f"a{n}", "message": {"id": f"m{n}", "model": MODEL,
                           "content": [], "usage": {"input_tokens": 1, "cache_read_input_tokens": ctx - 1,
                                                    "output_tokens": 1}}}
    boundary = {"type": "system", "subtype": "compact_boundary", "uuid": "b"}
    search = call(2, 30_000)
    search["message"]["content"] = [{"type": "tool_use", "id": "t", "name": "ToolSearch", "input": {}}]
    rows = [call(1, 20_000), boundary, search, call(3, 150_000)]
    reads = [call(1, 20_000), boundary, call(2, 60_000), call(3, 150_000)]
    t.write_text("".join(json.dumps(r) + "\n" for r in reads))
    assert claude_fit.rebound_floor(store, "S", str(t), 150_000) == 0            # new content, not a reload
    t.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert claude_fit.rebound_floor(store, "S", str(t), 150_000) == 150_000      # refilled at once
    rows += [call(n, 150_000) for n in range(4, 10)]
    t.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert claude_fit.rebound_floor(store, "S", str(t), 155_000) == 150_000      # still carried
    assert claude_fit.rebound_floor(store, "S", str(t), 120_000) == 0            # fewer tools loaded now


@pytest.mark.parametrize("read", [False, True])
def test_split_tool_search_and_subsequent_read(tmp_path, read):
    from ctxmage import claude_fit
    from ctxmage.store import Store

    path = tmp_path / "t.jsonl"
    rows = [dict(type="system", subtype="compact_boundary")]
    def call(mid, tokens, tool=None):
        rows.append(dict(type="assistant", message=dict(id=mid, model=MODEL,
            usage=dict(input_tokens=tokens), content=[dict(type="tool_use", name=tool)] if tool else [])))
    call("a", 30_000)
    call("a", 30_000, "ToolSearch")
    call("b", 32_000 if read else 170_000)
    call("b", 32_000 if read else 170_000, "Read" if read else None)
    if read:
        call("c", 170_000)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    floor = claude_fit.rebound_floor(Store(tmp_path), "s", str(path), 170_000)
    assert floor == (0 if read else 170_000)

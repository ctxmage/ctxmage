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
    def __init__(self, project, fixed, monkeypatch, name="S1"):
        self.project, self.fixed, self.mp, self.sid = project, fixed, monkeypatch, name
        self.path = project / f"{name}.jsonl"
        self.path.write_text("")
        self.entries, self.conv, self.n = [], 0, 0
        # read once, at session start: the docs don't say a running session picks up a new window
        self.trigger = compact_point.claude_trigger(MODEL, project, ours=-1)
        self.compactions = self.blocked = 0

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

    def _call(self, text):
        self.n += 1
        context = self.fixed + self.conv
        if context >= LIMIT:
            raise ContextLimit(context)
        self._write({"type": "assistant", "uuid": f"{self.sid}-a{self.n}", "isSidechain": False,
                     "message": {"id": f"{self.sid}-m{self.n}", "model": MODEL,
                                 "content": [{"type": "text", "text": text}],
                                 "usage": {"input_tokens": 3, "cache_read_input_tokens": context - 1003,
                                           "cache_creation_input_tokens": 1000, "output_tokens": 300}}})

    def _compact_if_due(self):
        in_a_row = 0
        while self.fixed + self.conv >= self.trigger:
            reactive = self.fixed + self.conv >= LIMIT - 20_000
            out = self._hook("PreCompact", trigger="auto", custom_instructions="")
            try:
                blocked = json.loads(out).get("decision") == "block"
            except ValueError:
                blocked = False
            if blocked:
                if reactive:            # the API already refused: blocking fails the request
                    raise ContextLimit(self.fixed + self.conv)
                self.blocked += 1
                return
            self.compactions += 1
            in_a_row += 1
            if in_a_row > 3:
                raise Thrash(f"{in_a_row - 1} compactions in a row left {self.fixed + self.conv:,} "
                             f"tokens, over the {self.trigger:,} trigger")
            self.conv = SUMMARY
            self._write({"type": "system", "subtype": "compact_boundary", "uuid": f"{self.sid}-b{self.n}"},
                        {"type": "user", "uuid": f"{self.sid}-s{self.n}", "isCompactSummary": True,
                         "message": {"role": "user", "content": "Summary of the conversation so far."}})
            self._hook("PostCompact", trigger="auto")
            self._call("(continuing after compaction)")

    def turn(self, i):
        self._write({"type": "user", "uuid": f"{self.sid}-u{i}",
                     "message": {"role": "user", "content": f"Step {i}: change module {i} and test it"}})
        restored = self._hook("UserPromptSubmit", prompt=f"Step {i}")
        self.conv += TURN + len(restored) // 4
        self._call(f"Changed module {i}; tests pass.")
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


def test_heavy_fixed_context_never_thrashes(project, monkeypatch):
    configure_claude()
    first = ClaudeCode(project, 275_000, monkeypatch).run(30)
    # the next session starts with a window that leaves real room for the conversation
    second = ClaudeCode(project, 275_000, monkeypatch, name="S2")
    assert second.trigger >= 275_000 + 100_000
    second.run(30)
    assert second.blocked == 0 and second.compactions >= 1
    assert first.compactions + first.blocked >= 1


def test_typical_fixed_context_keeps_the_200k_window(project, monkeypatch):
    configure_claude()
    session = ClaudeCode(project, 70_000, monkeypatch).run(30)
    assert session.trigger == 200_000 - 33_000
    assert session.compactions >= 3 and session.blocked == 0

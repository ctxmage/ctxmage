"""Optional Claude Code automatic PreCompact integration with a loopback Messages API."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest


class Messages(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if "count_tokens" in self.path:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"input_tokens": 12}')
            return
        self.server.calls += 1
        n = self.server.calls
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        usage = dict(input_tokens=275000, output_tokens=1)
        self.event("message_start", message=dict(id=f"msg_{n}", type="message", role="assistant",
                   model="claude-opus-5-5", content=[], stop_reason=None, usage=usage))
        if n == 1:
            block = dict(type="tool_use", id="toolu_test", name="Read", input={})
            delta = dict(type="input_json_delta", partial_json=json.dumps({"file_path": str(self.server.sample)}))
        else:
            block = dict(type="text", text="")
            delta = dict(type="text_delta", text="finished")
        self.event("content_block_start", index=0, content_block=block)
        self.event("content_block_delta", index=0, delta=delta)
        self.event("content_block_stop", index=0)
        self.event("message_delta", delta={"stop_reason": "tool_use" if n == 1 else "end_turn"}, usage=usage)
        self.event("message_stop")

    def event(self, name, **data):
        self.wfile.write(f"event: {name}\ndata: {json.dumps(dict(type=name, **data))}\n\n".encode())


@pytest.mark.skipif(not os.getenv("CLAUDE_TEST_BINARY"), reason="requires Claude CLI and loopback")
def test_automatic_compact_block_continues_turn(tmp_path):
    sample = tmp_path / "sample.txt"
    sample.write_text("sample")
    command = shlex.join([sys.executable, "-m", "ctxmage.hooks", "PreCompact", "claude"])
    settings = {"hooks": {"PreCompact": [{"matcher": "auto", "hooks": [
        {"type": "command", "command": command}]}]}}
    # Exercise the actual registered async startup command on an orphaned reply.
    from ctxmage import engine
    from ctxmage.store import Store
    store = Store(tmp_path)
    previous = tmp_path / "previous.jsonl"
    previous.write_text(json.dumps({"type": "user", "uuid": "old",
                                    "message": {"content": "previous request"}}) + "\n")
    with store.lock(store.session_file("old", "build.lock")):
        engine.build(store, engine.Config(), "old", str(previous), "previous response", lock_timeout=0)
    manifest = Path(__file__).resolve().parents[1] / "hooks/hooks.json"
    group = next(g for g in json.loads(manifest.read_text())["hooks"]["SessionStart"]
                 if "startup" in g["matcher"])
    group["hooks"][0]["command"] = shlex.join([sys.executable, "-m", "ctxmage.hooks", "Recover", "claude"])
    settings["hooks"]["SessionStart"] = [group]
    with HTTPServer(("127.0.0.1", 0), Messages) as server:
        server.sample, server.calls = sample, 0
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = dict(HOME=str(tmp_path), PATH=os.environ["PATH"], CI="1",
                       CLAUDE_CONFIG_DIR=str(tmp_path / ".claude"),
                       CTXMAGE_CONFIG_DIR=os.environ["CTXMAGE_CONFIG_DIR"],
                       PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
                       ANTHROPIC_BASE_URL=f"http://127.0.0.1:{server.server_port}",
                       ANTHROPIC_API_KEY="local-test", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                       CLAUDE_CODE_AUTO_COMPACT_WINDOW="200000")
            result = subprocess.run([os.environ["CLAUDE_TEST_BINARY"], "-p", "read sample.txt",
                                     "--settings", json.dumps(settings), "--model", "claude-opus-5-5",
                                     "--tools", "Read", "--allowedTools", "Read", "--max-turns", "4"],
                                    cwd=tmp_path, env=env, capture_output=True, timeout=30, text=True)
        finally:
            server.shutdown()
            thread.join()
    assert result.returncode == 0 and "finished" in result.stdout, result
    assert server.calls == 2
    assert any("previous response" in row["text"] for row in store.read_jsonl(engine.SEGMENTS))
    assert "compact_blocked" in (tmp_path / ".ctxmage/ledger.jsonl").read_text()
    logs = list((tmp_path / ".claude/projects").glob("*/*.jsonl"))
    assert logs and all(json.loads(line).get("subtype") != "compact_boundary"
                        for path in logs for line in path.read_text().splitlines())

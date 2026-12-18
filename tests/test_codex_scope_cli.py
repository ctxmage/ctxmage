"""Optional real Codex CLI test with synthetic usage and no model credentials."""
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from ctxmage import codex_setup

pytestmark = pytest.mark.skipif(os.getenv("CTXMAGE_TEST_CODEX_CLI") != "1",
                                reason="requires Codex CLI and a loopback socket")


class Responses(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.calls += 1
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        rid = f"resp{self.server.calls}"
        self.event("response.created", response={"id": rid})
        step = self.server.calls - 1
        if step in self.server.tools:
            # Force a second sampling step without executing any command.
            item = dict(type="function_call", call_id=f"c{step}", name="unknown", arguments="{}", id=f"item{step}")
        else:
            item = dict(type="message", id=f"item{step}", role="assistant",
                        content=[dict(type="output_text", text="done")])
        self.event("response.output_item.added", item=item)
        self.event("response.output_item.done", item=item)
        n = self.server.inputs[step]
        usage = dict(input_tokens=n, output_tokens=10, total_tokens=n + 10)
        self.event("response.completed", response=dict(id=rid, status="completed", usage=usage))

    def event(self, name, **data):
        payload = json.dumps({"type": name, **data})
        self.wfile.write(f"event: {name}\ndata: {payload}\n\n".encode())


@pytest.mark.parametrize("model,tokens", [("gpt-6.2-sol", 275_000), ("gpt-5.5", 215_000)])
def test_codex_compaction_matches_native_on_first_tool_step(tmp_path, model, tokens, monkeypatch):
    monkeypatch.setenv("CTXMAGE_CODEX_GROWTH_LIMIT", "1")

    def run(mode):
        home = tmp_path / mode
        home.mkdir()
        path = home / "config.toml"
        path.write_text("" if mode == "native" else
                        "model_auto_compact_token_limit = 200000  # set by ctxmage setup\n")
        if mode in ("migrated", "repeated", "refill", "disabled"):
            assert codex_setup.write_compact_limit(path) == "set"
        if mode == "disabled":
            with monkeypatch.context() as patch:
                patch.setenv("CTXMAGE_CODEX_GROWTH_LIMIT", "0")
                assert codex_setup.write_compact_limit(path) == "native"
        with path.open("a") as f:
            f.write(f'''model_provider = "localtest"
model = "{model}"
model_context_window = 1000000
[model_providers.localtest]
name = "localtest"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
''')
        server.calls = 0
        result = subprocess.run(
            ["codex", "exec", "--skip-git-repo-check", "--ephemeral", "hello"],
            cwd=home, env=dict(PATH=os.environ["PATH"], HOME=str(home), CODEX_HOME=str(home)),
            capture_output=True, timeout=20, check=True)
        return server.calls, result.stderr.count(b"context compacted")

    with HTTPServer(("127.0.0.1", 0), Responses) as server:
        server.inputs = [tokens] * 4
        server.tools = {0}
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            assert run("native") == (2, 0)
            assert run("legacy") == (3, 1)
            assert run("migrated") == (2, 0)
            if model == "gpt-6.2-sol":
                # 88 tool steps, growing by 20K each step. After seven
                # increments the 130K budget is spent. Expect a summary
                # then a return to the original 275K prefix each time.
                server.inputs, server.tools = [], set()
                for step in range(88):
                    server.tools.add(len(server.inputs))
                    server.inputs.append(tokens + (step % 8) * 20_000)
                    if step % 8 == 7:
                        server.inputs.append(server.inputs[-1])
                server.inputs.append(tokens)
                assert run("repeated") == (100, 11)  # 88 tools + 11 cuts + final answer
                # Tool definitions disappear after each summary and reload on
                # the next step. Verify the recovery suggested by the warning.
                server.inputs = [100_000, 270_000, 270_000] * 5 + [100_000]
                server.tools = set(range(15))
                assert run("refill") == (16, 5)
                assert run("disabled") == (16, 0)
        finally:
            server.shutdown()
            thread.join()

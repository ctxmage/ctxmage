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
        if self.server.calls == 1:
            # Force a second sampling step without executing any command.
            item = dict(type="function_call", call_id="c1", name="unknown", arguments="{}", id="item1")
        else:
            item = dict(type="message", id="item2", role="assistant",
                        content=[dict(type="output_text", text="done")])
        self.event("response.output_item.added", item=item)
        self.event("response.output_item.done", item=item)
        n = self.server.tokens
        usage = dict(input_tokens=n, output_tokens=10, total_tokens=n + 10)
        self.event("response.completed", response=dict(id=rid, status="completed", usage=usage))

    def event(self, name, **data):
        payload = json.dumps({"type": name, **data})
        self.wfile.write(f"event: {name}\ndata: {payload}\n\n".encode())


@pytest.mark.parametrize("model,tokens", [("gpt-6.2-sol", 275_000), ("gpt-5.5", 215_000)])
def test_codex_compaction_matches_native_on_first_tool_step(tmp_path, model, tokens):
    def run(mode):
        home = tmp_path / mode
        home.mkdir()
        path = home / "config.toml"
        path.write_text("" if mode == "native" else
                        "model_auto_compact_token_limit = 200000  # set by ctxmage setup\n")
        if mode == "migrated":
            assert codex_setup.write_compact_limit(path) == "set"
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
        return server.calls, b"context compacted" in result.stderr

    with HTTPServer(("127.0.0.1", 0), Responses) as server:
        server.tokens = tokens
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            assert run("native") == (2, False)
            assert run("legacy") == (3, True)
            assert run("migrated") == (2, False)
        finally:
            server.shutdown()
            thread.join()

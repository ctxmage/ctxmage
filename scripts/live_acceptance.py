#!/usr/bin/env python3
"""Install and test real agent hook delivery. Run ONLY on a disposable VM/CI worker.

Requires an installed agent CLI and a dedicated CTXMAGE_TEST_OPENAI_API_KEY or
CTXMAGE_TEST_ANTHROPIC_API_KEY. Existing logins and API credentials are never copied.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time

from install_smoke import ROOT, MARKER, bash_in, check_session, copy_source, isolated_env


def redact(text, secret):
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    return (text or "").replace(secret, "[REDACTED]") if secret else (text or "")


def run_step(command, env, cwd, *, label, logs, secret="", payload=None, timeout=300,
             heartbeat=5):
    print(f"[start] {label}", flush=True)
    started = time.monotonic()
    def invoke():
        return subprocess.run([str(x) for x in command], env=env, cwd=cwd, input=payload,
                              capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(invoke)
        try:
            while True:
                try:
                    result = future.result(timeout=heartbeat)
                    break
                except FutureTimeout:
                    if future.done():
                        result = future.result()  # propagate a real task exception; handle completion races
                        break
                    print(f"[running] {label} ({int(time.monotonic() - started)}s)", flush=True)
        except subprocess.TimeoutExpired as exc:
            logs[label] = redact((exc.stdout or b"") if isinstance(exc.stdout, bytes) else exc.stdout, secret)
            logs[label] += "\n" + redact(exc.stderr, secret)
            raise RuntimeError(f"{label} exceeded {timeout}s") from None
    logs[label] = redact(result.stdout + "\n" + result.stderr, secret)
    if result.returncode:
        raise RuntimeError(f"{label} failed (exit {result.returncode}).\n" + logs[label][-4000:])
    print(f"[done] {label} ({int(time.monotonic() - started)}s)", flush=True)
    return result.stdout


def save_diagnostics(root: Path, logs: dict, secret="") -> Path:
    """Keep selected redacted text only. Never copy auth files or raw transcripts."""
    destination = Path(tempfile.mkdtemp(prefix="ctxmage-live-diagnostics-"))
    report = dict(logs)
    for relative in ("user home/.codex/hooks.json", "live project \u00e9/.ctxmage/errors.log",
                     "live project \u00e9/.ctxmage/hook.log", "live project \u00e9/.ctxmage/last_session.json"):
        path = root / relative
        if path.is_file():
            report[relative] = path.read_text(encoding="utf-8", errors="replace")[-16000:]
    state = root / "live project \u00e9/.ctxmage"
    report["state files"] = sorted(p.name for p in state.iterdir()) if state.is_dir() else []
    (destination / "diagnostics.json").write_text(
        redact(json.dumps(report, indent=2, ensure_ascii=False), secret), encoding="utf-8")
    return destination


def resolve_agent(agent: str, env: dict, agent_cli: str | None = None) -> str:
    executable = shutil.which(agent_cli or agent, path=env.get("PATH", ""))
    if not executable:
        raise RuntimeError(f"Cannot find {agent_cli or agent!r} on PATH. Install the {agent} CLI "
                           "or pass --agent-cli with the full path to its executable. "
                           "An installed editor extension may bundle a CLI without adding it to PATH.")
    executable = str(Path(executable).resolve())
    # Claude setup also locates its CLI by name. This changes only the child environment.
    env["PATH"] = str(Path(executable).parent) + os.pathsep + env.get("PATH", "")
    return executable


def validate_agent_version(agent: str, version: str):
    other = "codex" if agent == "claude" else "claude"
    if other in version.lower():
        raise RuntimeError(f"Selected --agent {agent}, but the executable identifies itself as {version!r}. "
                           f"Pass --agent-cli with the {agent} executable, or omit it when {agent} is on PATH.")


def acceptance(root: Path, agent: str, *, interactive=False, agent_cli=None, logs=None):
    key_name = "CTXMAGE_TEST_OPENAI_API_KEY" if agent == "codex" else "CTXMAGE_TEST_ANTHROPIC_API_KEY"
    key = os.environ.get(key_name)
    if not key:
        raise RuntimeError(f"Missing {key_name}; use a dedicated test credential, not your normal login")
    env = isolated_env(root)
    logs = {} if logs is None else logs
    def execute(command, env, cwd, *, label, **kwargs):
        return run_step(command, env, cwd, label=label, logs=logs, secret=key, **kwargs)
    executable = resolve_agent(agent, env, agent_cli)
    version = execute([executable, "--version"], env, root, label="Check agent version").strip()
    validate_agent_version(agent, version)
    print(f"[info] {version}; test files: {root}", flush=True)
    source = root / "source checkout"
    copy_source(ROOT, source)
    # The public marketplace pins the plugin to a release tag; this run tests the checkout itself.
    market = source / ".claude-plugin" / "marketplace.json"
    listing = json.loads(market.read_text(encoding="utf-8"))
    listing["plugins"][0]["source"] = "./"
    market.write_text(json.dumps(listing, indent=2) + "\n", encoding="utf-8")
    if agent == "claude":
        if os.name == "nt":
            env["CLAUDE_CODE_GIT_BASH_PATH"] = bash_in(env)
        # Install precisely this checkout, rather than whatever public main currently holds.
        execute([executable, "plugin", "marketplace", "add", source], env, root, label="Register test marketplace")
    execute([sys.executable, source / "install.py", "--agent", agent], env, root, label="Install ctxmage")
    project = root / "live project \u00e9"
    project.mkdir()
    execute(["git", "init", project], env, root, label="Create test project")
    if agent == "codex":
        # Supported login flow works in both exec and the interactive trust check.
        # The key goes over stdin, never into command arguments or the host login.
        execute([executable, "login", "--with-api-key"], env, project,
                label="Authenticate isolated test account", payload=key + "\n")
    else:
        env["ANTHROPIC_API_KEY"] = key
    prompt = (f"Remember this exact test marker: {MARKER}. Reply with that marker only. "
              "Do not use tools, execute commands, or modify files.")
    if agent == "codex":
        if interactive:
            command = [executable, prompt]
        else:
            help_text = execute([executable, "exec", "--help"], env, project, label="Check hook automation support")
            if "--dangerously-bypass-hook-trust" not in help_text:
                raise RuntimeError("This Codex version lacks automated hook trust; use --interactive and /hooks")
            # Supported invocation-scoped automation option, restricted to a disposable machine
            # and the installer-generated hooks from the checkout being tested. Does not
            # bypass command approvals or the agent sandbox. UI trust is a separate check.
            command = [executable, "exec", "--dangerously-bypass-hook-trust", prompt]
    else:
        command = [executable, prompt] if interactive else [executable, "-p", prompt]
    if interactive:
        print("Review hooks in the agent, send the marker prompt again if needed, then exit.", flush=True)
        result = subprocess.run(command, env=env, cwd=project, timeout=600)
        if result.returncode:
            raise RuntimeError(f"{agent} exited with {result.returncode}")
    else:
        execute(command, env, project, label="Run agent session", timeout=300)
    # Stop runs asynchronously; both agents flush at SessionEnd. Never invoke a hook or
    # `build` here: a successful result must come from the real agent's event dispatch.
    deadline = time.monotonic() + 60
    next_notice = time.monotonic()
    last_error = None
    print("[start] Verify agent-triggered hooks, map, recall and stats", flush=True)
    while time.monotonic() < deadline:
        try:
            stats = check_session(env, project, agent)
            state = project / ".ctxmage"
            session = json.loads((state / "last_session.json").read_text(encoding="utf-8"))
            assert Path(session["transcript_path"]).resolve().is_relative_to(root.resolve())
            records = [json.loads(line) for line in (state / "hook.log").read_text().splitlines()]
            assert any(r.get("event") in ("Stop", "SessionEnd") and r.get("turns", 0) > 0
                       and r.get("session") == session["session_id"] for r in records)
            break
        except (AssertionError, OSError, ValueError, RuntimeError) as exc:
            last_error = exc
            if time.monotonic() >= next_notice:
                state = project / ".ctxmage"
                print(f"[waiting] {(60 - max(0, int(deadline - time.monotonic())))}s: "
                      + ("ctxmage state exists; waiting for map/stats" if state.exists()
                         else "no ctxmage state yet; checking hook delivery"), flush=True)
                next_notice = time.monotonic() + 5
            time.sleep(0.5)
    else:
        raise RuntimeError(f"No verified agent-built map/stats after 60s. Check hook execution, "
                           f"plugin enablement, transcript format and async Stop delivery. {last_error}")
    print(json.dumps({"result": "PASS", "agent": agent, "version": version,
                      "os": platform.system(), "architecture": platform.machine(),
                      "python": platform.python_version(), "calls": stats["calls"],
                      "hook_trust": "interactive review" if interactive else "automation invocation",
                      "checks": ["install", "agent build hook", "map", "evidence", "recall", "stats"]}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", choices=("codex", "claude"), required=True)
    parser.add_argument("--agent-cli", help="full path to an agent executable that is not on PATH")
    parser.add_argument("--disposable-machine", action="store_true",
                        help="confirm this is a disposable VM/CI worker without personal state")
    parser.add_argument("--interactive", action="store_true", help="review trust in the real terminal UI")
    args = parser.parse_args()
    if not args.disposable_machine:
        parser.error("Use a disposable VM/CI worker and pass --disposable-machine. "
                     "Environment overrides alone cannot isolate third-party agent system settings/keychains.")
    with tempfile.TemporaryDirectory(prefix="ctxmage-live-acceptance-") as directory:
        logs = {}
        try:
            acceptance(Path(directory), args.agent, interactive=args.interactive,
                       agent_cli=args.agent_cli, logs=logs)
        except Exception as exc:
            key_name = "CTXMAGE_TEST_OPENAI_API_KEY" if args.agent == "codex" else "CTXMAGE_TEST_ANTHROPIC_API_KEY"
            secret = os.environ.get(key_name, "")
            logs["failure"] = str(exc)
            destination = save_diagnostics(Path(directory), logs, secret)
            print(f"[FAIL] {redact(str(exc), secret)}\nRedacted diagnostics: {destination / 'diagnostics.json'}", flush=True)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

# Installation and session acceptance tests

There are three layers. A passing simulated session does not claim that an agent
loaded its hooks; the live layer checks that separately.

| Layer | What it proves | Runs |
|---|---|---|
| `python -m pytest -q` | Parsers, builders, retrieval, accounting, setup logic, and runner failure criteria | Every PR and push to main |
| `python scripts/install_smoke.py --agent both` | Real isolated installation, generated commands, map/evidence/recall/stats, reinstall and removal | Every PR and push to main |
| `python scripts/live_acceptance.py --agent codex --disposable-machine` | Real installation and agent-triggered hooks producing a map and usage stats | Manually dispatched CI, or a disposable VM |

To check when Codex compacts a conversation, run
`CTXMAGE_TEST_CODEX_CLI=1 python -m pytest -q tests/test_codex_scope_cli.py`.
This optional check requires a Codex CLI that supports conversation growth limits
and permission to open a local socket. It uses temporary homes and a mock server
without model credentials.

To verify that Claude Code continues after a blocked automatic compaction, set
`CLAUDE_TEST_BINARY` to the Claude executable and run `python -m pytest -q tests/test_claude_cli.py`.
This check uses a temporary home, a local mock API and the Read tool.

## Simulated installation smoke test

Run with Python 3.11+ from a checkout. No pytest installation or agent credentials
are needed. Internet access is needed for pip build dependencies. Claude scenarios
require Bash; Windows needs Git for Windows, including Git Bash.

```sh
python scripts/install_smoke.py --agent codex
python scripts/install_smoke.py --agent claude
python scripts/install_smoke.py --agent both
```

Each run creates and deletes a system temporary directory. All source builds occur
in a copied checkout; installation uses the real `install.py` and a fresh venv.
User homes, agent configuration, skills, ctxmage state, pip caches, and temporary
files are redirected there. Personal provider credentials, Python import paths,
agent configuration overrides, and user pip configuration are not inherited.
`CI=1` suppresses reporting without changing the installed telemetry defaults.
Nothing is added to the host PATH or shell profiles.

Claude's **management CLI is a test double** supporting only the marketplace and
plugin commands used by setup. It copies this checkout into a fake marketplace.
It never launches a model. The test reads the resulting hook definitions and runs
their commands through the native shell (Git Bash for Claude on Windows), rather
than importing and calling handlers. Codex commands come from the installed
`hooks.json`; Claude commands come from the copied plugin's `hooks/hooks.json`.

Synthetic transcripts include a unique marker and known token usage. Checks require:

- The package imports from the new venv, outside the checkout.
- Existing unrelated settings/hooks survive installation and repeated setup.
- The normal build threshold skips the short transcript, while a test-only zero
  threshold creates the map through the installed Stop command.
- Session agent, map marker, transcript evidence, and positive usage/cost agree.
- Installed CLI `show`, `recall`, JSON stats and human-readable stats succeed;
  JSON stats match the known input, cached input and output counts.
- Repeating Stop does not duplicate the map.
- Reinstallation does not duplicate Codex hooks or Claude permissions.
- Removal preserves project maps and unrelated Codex hooks; no report is sent.

Failures return a nonzero exit status; temporary files are cleaned up on normal
exit and exceptions. The smoke test intentionally does not prove real plugin
discovery, trust UI behavior, or live agent event delivery.

## Real-agent acceptance

Run this only on a disposable VM or GitHub-hosted runner with no personal state.
The script requires `--disposable-machine` because environment overrides cannot
isolate system-managed settings, OS credential stores, or all third-party agent
behavior. Do not use a personal machine or a persistent self-hosted CI runner.

Install the real agent CLI first, plus Git (Git Bash on Windows). Supply a dedicated,
limited-budget test key using the runner's secret/environment mechanism:

The agent executable must be on PATH. If an editor extension bundles the CLI
without registering it on PATH, pass `--agent-cli "<full path to executable>"`.
This adds its directory only to the test's child-process PATH. Missing CLI errors
mean command discovery failed; they do not prove that no copy exists on disk.

| Agent | Test secret |
|---|---|
| Codex | `CTXMAGE_TEST_OPENAI_API_KEY` |
| Claude Code | `CTXMAGE_TEST_ANTHROPIC_API_KEY` |

Existing agent login files and normal API key environment variables are not copied.
The chosen test credential is forwarded only to the selected agent after installation.
Claude's marketplace is pre-registered from the temporary copy of this checkout,
so acceptance tests exercise the candidate code, not public `main`.

```sh
python scripts/live_acceptance.py --agent codex --disposable-machine
python scripts/live_acceptance.py --agent claude --disposable-machine
```

The agent receives a short marker prompt and is told not to use tools. The test
sets the build threshold to zero and waits up to 60 seconds after the session ends
for async Stop completion. Both agents also flush synchronously at SessionEnd because
short command-line sessions can exit before background indexing finishes. It requires a matching
successful Stop or SessionEnd build log entry, a
session transcript inside the temporary tree, a map and evidence containing the
marker, working recall, and nonzero token usage/cost from the installed CLI.
Codex limits SessionEnd to three seconds. Claude setup supplies a five-second exit
budget in user settings because plugin hook timeouts cannot raise Claude's default
1.5-second overall budget. Existing explicit timeout preferences are preserved.
This final flush skips the Stop hook's
transcript-lag delay and telemetry work; it is a best-effort fallback, not a way to
finish large backlogs or paid model builds at exit.
The runner **never invokes a hook or builds the map itself**. Missing hook delivery,
an untrusted/disabled plugin, unsupported transcript format, or empty stats fail.
It prints a small JSON result with agent version, OS, architecture, and checks.
Raw transcripts and credentials are not uploaded as artifacts.

Each command prints its stage and a progress update every five seconds. On failure,
the runner prints the path to a separate temporary `ctxmage-live-diagnostics-*`
folder containing redacted command stdout/stderr, hook definitions, and available
ctxmage error/session logs. This folder remains for inspection; the installation,
test login and original session files are still removed. Auth files and transcript
evidence are never copied into the diagnostics bundle. The dedicated test key is
redacted. Nothing is uploaded automatically.

Automated Codex runs use the documented invocation-scoped
`--dangerously-bypass-hook-trust` option for vetted test checkout hooks. This does
not disable agent command approvals or sandboxing. It verifies event delivery;
it does not test the user's initial hook-review UI. Older versions without this
option fail with instructions to use interactive mode instead.

To check normal interactive hook review on a disposable VM:

```sh
python scripts/live_acceptance.py --agent codex --disposable-machine --interactive
```

Review hooks with `/hooks`, send the printed marker prompt again if necessary,
then exit. The same validation runs. Claude can also use `--interactive` to inspect
plugin loading in its normal terminal UI. Dedicated test keys are still required.

The **Live agent acceptance** GitHub Actions workflow is `workflow_dispatch` only:
it makes paid model calls and never runs on fork PRs. Add the two repository test
secrets, choose the workflow, and select agent package versions. For a release,
use exact versions and retain the workflow run as the evidence. The default
`latest` values are useful for checking upstream compatibility. A missing test
credential fails the affected job instead of recording a misleading pass.

## Platform coverage and limits

PR smoke CI runs Codex, Claude and both-agent installation on Ubuntu (x64/ARM64),
macOS (Apple Silicon/Intel) and Windows (x64), using Python 3.11 and 3.13. Live CI
covers each agent on the three default OS runners using Python 3.13 and Node 22.
Output identifies the actual CPU architecture;
runner labels alone are not a promise about every processor or OS release.

Additional Linux distributions, Windows ARM/WSL, older OS versions, other Python
versions and shells require additional runners. Desktop apps and IDE extensions
also need their own acceptance checks; CLI tests do not establish their behavior.
These tests do not yet exercise live compaction, fresh-thread restore, subscription
login flows, standalone downloaded-installer bootstrap, or every upgrade path.

References: [Codex hooks](https://learn.chatgpt.com/docs/hooks),
[Codex CLI authentication](https://learn.chatgpt.com/docs/cli/reference),
[Claude CLI](https://code.claude.com/docs/en/cli-reference), and
[Claude configuration locations](https://code.claude.com/docs/en/settings).
Runner labels follow [GitHub's runner reference](https://docs.github.com/en/actions/reference/runners/github-hosted-runners).

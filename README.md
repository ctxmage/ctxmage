# ctxmage - Context Mage

### Fewer tokens. More coding. Better context.

**Context Mage (ctxmage)** is an open-source context management layer for AI coding agents. It cuts token use, lowers costs and keeps continuity across long coding sessions.

Available for **Claude Code and Codex**.

Free. Local. No API keys. No extra LLM calls.

## Why ctxmage?

Ever found yourself:

- Burning through your Claude Code or Codex usage limits?
- Paying more and more for the same coding session as it grows longer?
- Losing important context after compaction?
- Repeating instructions your agent should already know?
- Starting a fresh session just to escape an overloaded context window?

Your coding agent doesn't need its entire conversation history for every task. It needs the **right context at the right time**.

That's what ctxmage is built for.

## Make every token count

ctxmage keeps a map of your coding sessions as you work: what you asked for, what was done, your standing rules and the files involved.

Instead of carrying an ever-growing conversation into every model call, your agent continues with a smaller, relevant context and looks up earlier details when it needs them.

**Compaction doesn't have to mean forgetting. Starting fresh doesn't have to mean starting over.**

## What you get

| | Benefit |
|---|---|
| Lower costs | Less unnecessary token use and lower API costs. |
| More from your subscription | Make your Claude or ChatGPT usage allowance go further. |
| Context continuity | Carry what matters across compactions and fresh sessions. |
| Rules that stick | "From now on…" and "never…" instructions are kept and restored first. |
| On-demand recall | Your agent can fetch exact details from earlier work when needed. |
| Measurable savings | See how much ctxmage estimates you've saved. |
| Cross-agent context | Claude Code and Codex share the same project map. |
| No extra inference cost | Building and searching the map needs no model calls. |

## Built for developers

- **Automatic by design.** Install it and carry on coding. ctxmage works in the background.
- **Your agent, your workflow.** No new coding environment, no model switching and no API keys.
- **Local maps.** Your map stays in your project. Optional [usage reports](#usage-reports) are on by default and exclude code, prompts, file names and map contents.
- **Open source.** Apache 2.0 licensed. Inspect it, extend it and contribute.

## Don't take our word for it. Measure it.

ctxmage has built-in token and cost reporting, so you can see the estimated savings in your own sessions rather than relying on generic benchmarks. `/ctxmage:map-stats` shows them in dollars, or as plan usage if you're on a subscription.

**[Install it](#install). Code as usual. See what you save.**

If ctxmage saves you tokens, a ⭐ on this repo helps other developers find it.

## Install

**Let your agent do it.** Paste this into Claude Code or Codex:

```text
Install ctxmage by following https://raw.githubusercontent.com/ctxmage/ctxmage/main/AGENT_INSTALL.md
```

It checks your setup, tells you what it will change, installs once you say yes, and checks the result. At the end, your agent explains how to switch it on. The instructions it follows are in [AGENT_INSTALL.md](AGENT_INSTALL.md).

**To install by hand:** you need Python 3.11 or newer and your coding agent installed. Download [install.py](https://raw.githubusercontent.com/ctxmage/ctxmage/main/install.py), then run it for the agent you use. You can also run it from a downloaded or cloned copy of this repository.

### Claude Code

```bash
python install.py --agent claude
```

The installer registers the plugin and configures permission for map lookups. Restart Claude Code afterward.

### Codex

```bash
python install.py --agent codex
```

After installation, review and trust each ctxmage hook in Codex. Other tools may appear in the same list. Look for `ctxmage` in the command.

- **VS Code** — In the Codex panel, click the **Settings** gear, select **Hooks**, then click **Trust** on each ctxmage hook.
- **Desktop app** — Open **Settings → Hooks** or select **Review hooks** near the message box.
- **CLI** — Run `codex` in a terminal, then type `/hooks`.

If an update changes a hook, use the same steps to review it again.

### Both agents

```bash
python install.py --agent both
```

Both agents share the same project map. On macOS and Linux, use `python3` if that is your Python 3.11+ command.

The installer creates an isolated Python environment, backs up the agent configuration files it touches, and prints the backup location. It does not change PATH or shell profiles. For manual commands below, use `ctxmage` if it is already on PATH, or the full Python command printed by the installer. Your agent's hooks and skill use the installed paths automatically.

**To update** to the latest release, run `ctxmage update` (in Claude Code: `/ctxmage:update`).

Add `--dry-run` to preview installation steps without changing anything. If ctxmage is already installed through another package manager, run `ctxmage setup --agent codex` (or `claude` / `both`) to configure it. `ctxmage setup --agent codex --remove` disconnects Codex while keeping the package and project maps; use the corresponding agent name for Claude Code or both.

## Using it

Work as usual. There's nothing to run. Both Claude Code and Codex update the map through a background hook after each completed turn, once the conversation passes the build threshold (50k tokens by default). Before compaction or a requested fresh start, ctxmage brings the map up to date regardless of size. Your agent can use recall whenever it needs earlier details.

After compaction, ctxmage restores relevant context from the map so you can keep working. Your agent can recall earlier details whenever it needs them.

Starting or resuming a session also retries unfinished map updates from other sessions in the same project. If the map stops updating, run `ctxmage doctor` in the project to check for unresolved hook failures.

Setup keeps any auto-compact limit you've already set. Codex uses its own defaults unless you opt in to a conversation growth limit.

### Claude Code

Setup leaves room for conversation by adjusting the compaction window. Use `/autocompact` to set it yourself.

To start a fresh conversation instead, run `/ctxmage:map-reset [focus]`, then `/clear`. The new conversation opens with the map's context instead of a summary.

| Command | What it does |
|---|---|
| `/ctxmage:map-stats` | This session's cost and what ctxmage saved |
| `/ctxmage:map-savings` | The same, across every restored session in this project |
| `/ctxmage:map-recall <query>` | Look up a detail from earlier work |
| `/ctxmage:map-focus [topic]` | Choose what the next restore centres on (no topic clears it) |
| `/ctxmage:map-reset [focus]` | Prepare a fresh start, then run `/clear` |
| `/ctxmage:map-show` | A short summary of the map's shape and open tasks |
| `/ctxmage:version` | Which edition and version is installed (also `ctxmage version`) |
| `/ctxmage:update` | Update to the latest release (also `ctxmage update`) |

### Codex

Set `CTXMAGE_CODEX_GROWTH_LIMIT=1` during setup only if every Codex client sharing your configuration supports `body_after_prefix`. Setup remembers your choice and budget across updates. If ctxmage warns that context repeatedly refilled after compaction, set it to `0` during setup to disable the limit and start a new thread.

Ask Codex to recall earlier details, show the map, choose a focus, or report savings in plain language. Your agent can use recall throughout the session.

Use `/compact` to shorten the conversation and continue with relevant map context. For a fresh start, ask Codex to "reset the context map", then open a new thread in the same workspace.

## What the map holds

- One entry per prompt you send, with the assistant's closing summary of what was done.
- Recognised standing rules, each as its own entry, prioritised in restores.
- The files each piece of work touched.
- Excerpts of the transcript behind each entry (tool output, written files, commands), so recall can find the exact text.

It's built from the transcript's structure, without a model, so building it costs nothing.

Everything lives in `<project>/.ctxmage/`, which is kept out of git automatically. Delete the folder to start the map over.

## How the saving is measured

After each restore, ctxmage prices every model call twice, at API list prices: once as it was sent, and once as it would have been with the full history still attached. The difference is the saving. The cost with ctxmage includes Claude Code's own compaction calls.

On a subscription plan (Claude Pro or Max, or ChatGPT for Codex) you don't pay per token, so the reports show how much less of your plan's usage the work took instead. ctxmage detects which applies from your login. It reads only the billing type, nothing else.

The comparison assumes the same work would have been done either way. It says nothing about answer quality.

## Usage reports

Basic reports help us see which setups save tokens and where compaction costs more. By default, ctxmage sends reports with a random install ID, setup categories, model usage and estimated savings. Reports never include your code, prompts, file names or map contents.

Run `ctxmage telemetry show` to preview the next report locally. You can disable reports at any time with `ctxmage telemetry off`.

`ctxmage telemetry send` sends the report now instead of waiting for the next hourly one. `CTXMAGE_TELEMETRY=0` or `DO_NOT_TRACK=1` turn it off too. [TELEMETRY.md](TELEMETRY.md) lists every field, and [telemetry/schema.json](telemetry/schema.json) is the exact format the server accepts.

## Settings

Put settings in `<project>/.ctxmage/config.toml`, or set them as `CTXMAGE_<NAME>` environment variables:

| Setting | Default | What it does |
|---|---|---|
| `nudge_threshold` | `200000` | Conversation size, in tokens, at which the hint appears |
| `rehydrate_budget` | `2000` | Size of the context a restore adds, in tokens |
| `restore_file_budget` | `3000` | Size of the fuller restore file Claude can read, in tokens |
| `compact_window` | Claude Code `200000`, Codex opt-in `130000` | Set `CTXMAGE_COMPACT_WINDOW` before setup to choose the Claude Code window or Codex growth limit (minimum `100000` tokens). |
| `build_min_tokens` | `50000` | Skip building until the conversation passes this size; `0` builds from the first turn |
| `restore_on_compact` | `true` | Add the map's context after every compact |
| `steer_compact` | `true` | Give the map to `/compact` as instructions for its summary |
| `plan` | `auto` | `subscription` or `api`, if plan detection gets it wrong |
| `report_details` | `false` | Always show the detailed breakdown in the reports |
| `star_hint` | `true` | Once you've saved a clear amount, the reports ask for a GitHub star one time; `false` never asks |

## Windows

Install Python 3.11+ and [Git for Windows](https://git-scm.com/download/win). Claude Code runs the hooks in Git Bash; without it, the hooks don't run.

## Developing

```bash
git clone https://github.com/ctxmage/ctxmage && cd ctxmage && ./scripts/setup.sh
```

This makes a `.venv` with the test tools (`.venv/bin/pytest -q`). To try your clone in Claude Code for one session, run `claude --plugin-dir "$PWD"`.

Extensions can register builders and retrieval backends. Their interfaces are documented in `src/ctxmage/builders/__init__.py` and `src/ctxmage/backends/__init__.py`.

For isolated installation smoke tests and real Claude Code/Codex session checks,
see [TESTING.md](TESTING.md). PR CI tests real installation with simulated agent
events on Windows, macOS and Linux; the separate live acceptance workflow uses
dedicated test credentials and runs only when requested.

## Design partners (Pro)

I'm shaping a Pro version for heavy users and teams. If you run long Claude Code or Codex sessions and want free early access in exchange for honest feedback, DM [@LekachRan](https://x.com/LekachRani) on 𝕏 or email [ran.lekach@ctxmage.com](mailto:ran.lekach@ctxmage.com?subject=ctxmage%20Pro%20design%20partner).

## Licence

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).

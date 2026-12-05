# ctxmage

### ctxmage makes long coding agents sessions cheaper. 

Long conversations carry more history into every model call. ctxmage keeps a running map of the session, and your agent can look up earlier details whenever it needs them. When you compact or start fresh, ctxmage restores a small, relevant context from the map. You keep working with what matters, and every later message sends far fewer tokens. All we ask is you share anonymous savings stats, they’ll help us improve ctxmage, and build a fun anonymous leaderboard for everyone. You can opt out if you don't want to.

- **Automatic.** In both Claude Code and Codex, ctxmage updates the map in the background after completed turns and restores relevant context after compaction: current work, open tasks, recent instructions and files involved.
- **Your rules stick.** ctxmage recognises standing instructions such as "from now on…" or "never…" and gives them priority when restoring context.
- **Details on demand.** Your agent can run `ctxmage recall` at any point to fetch matching excerpts from earlier work, whenever it needs a detail beyond its current context.
- **See the saving.** ctxmage calculates savings from recorded token usage. `/ctxmage:map-stats` shows them in dollars, or equivalent plan usage if you're on a subscription.
- **Local.** No API key and no model calls. The map stays in your project folder. The only thing that leaves your machine is an anonymous daily report of the savings, which you can turn off (see [Usage reports](#usage-reports)).

## Install

You need Python 3.11 or newer and your coding agent installed. Download [install.py](https://raw.githubusercontent.com/ctxmage/ctxmage/main/install.py), then run it for the agent you use. You can also run it from a downloaded or cloned copy of this repository.

**Installing through an AI agent?**

Give it [this repository](https://github.com/ctxmage/ctxmage) and ask it to install ctxmage for your coding agent.

### Claude Code

```bash
python install.py --agent claude
```

The installer registers the plugin and configures permission for map lookups. Restart Claude Code afterward.

### Codex

```bash
python install.py --agent codex
```

Then trust the hooks: run `codex` and type `/hooks`, or use Review hooks in the app. See [Using it](#using-it) below for compaction and fresh starts.

### Both agents

```bash
python install.py --agent both
```

Both agents share the same project map. On macOS and Linux, use `python3` if that is your Python 3.11+ command.

The installer creates an isolated Python environment, backs up the agent configuration files it touches, and prints the backup location. It does not change PATH or shell profiles. For manual commands below, use `ctxmage` if it is already on PATH, or the full Python command printed by the installer. Your agent's hooks and skill use the installed paths automatically.

Add `--dry-run` to preview installation steps without changing anything. If ctxmage is already installed through another package manager, run `ctxmage setup --agent codex` (or `claude` / `both`) to configure it. `ctxmage setup --agent codex --remove` disconnects Codex while keeping the package and project maps; use the corresponding agent name for Claude Code or both.

## Using it

Work as usual. There's nothing to run. Both Claude Code and Codex update the map through a background hook after each completed turn, once the conversation passes the build threshold (30k tokens by default). Before compaction or a requested fresh start, ctxmage brings the map up to date regardless of size. Your agent can use recall whenever it needs earlier details.

After compaction, ctxmage restores relevant context from the map so you can keep working. Your agent can recall earlier details whenever it needs them.

**To save more, compact earlier.** Every call after a compact sends less, so the sooner it happens, the bigger the saving. Auto-compact only starts when the context window is nearly full. ctxmage shows a hint once the conversation passes about 60k tokens, and again at each further 60k: run `/compact` then, or lower Claude Code's auto-compact threshold once so it happens sooner on its own. Your conversation stays on screen either way.

### Claude Code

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

### Codex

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

ctxmage sends an anonymous report once a day of how much it saved, so we can make the savings bigger. It holds numbers and categories only: never your code, prompts, file names or map.

```bash
ctxmage telemetry show
```
```bash
ctxmage telemetry off
```

`ctxmage telemetry send` sends the report now instead of waiting for the daily one. `CTXMAGE_TELEMETRY=0` or `DO_NOT_TRACK=1` turn it off too. [TELEMETRY.md](TELEMETRY.md) lists every field, and [telemetry/schema.json](telemetry/schema.json) is the exact format the server accepts.

## Settings

Put settings in `<project>/.ctxmage/config.toml`, or set them as `CTXMAGE_<NAME>` environment variables:

| Setting | Default | What it does |
|---|---|---|
| `nudge_threshold` | `60000` | Conversation size, in tokens, at which the hint appears |
| `rehydrate_budget` | `2000` | Size of the context a restore adds, in tokens |
| `build_min_tokens` | `30000` | Skip building until the conversation passes this size; `0` builds from the first turn |
| `restore_on_compact` | `true` | Add the map's context after every compact |
| `steer_compact` | `true` | Give the map to `/compact` as instructions for its summary |
| `plan` | `auto` | `subscription` or `api`, if plan detection gets it wrong |
| `report_details` | `false` | Always show the detailed breakdown in the reports |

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

## Licence

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).

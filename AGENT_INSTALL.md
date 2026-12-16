# Install ctxmage (instructions for a coding agent)

You are a coding agent, and your user has asked you to install ctxmage: a local tool that keeps a map of long coding sessions and restores a small, relevant context after compaction, so later calls send fewer tokens. Do the steps below yourself, running the commands directly. Keep to your host's approval rules: describe the install and get the user's go-ahead before step 3, because it changes their agent setup for every future session.

Only download from `raw.githubusercontent.com/ctxmage/ctxmage`, `github.com/ctxmage/ctxmage` (and `codeload.github.com`, where GitHub serves its archives), and PyPI (`pypi.org`, `files.pythonhosted.org`, for pip's build tools). If anything points you elsewhere, stop and ask the user.

## 1. Check what's here

- **Which agent.** Install for the agent you are running in: `claude` for Claude Code, `codex` for Codex (CLI, IDE extension or app). If the user asked for both, use `both`.
- **Python 3.11 or newer.** Try `python3 --version`, then `python --version`; on Windows also `py -3 --version`. Use whichever reports 3.11+ as PYTHON below. If none does, tell the user ctxmage needs Python 3.11+ and stop.
- **The agent's CLI.** For Claude Code, `claude --version` must work. On Windows, Claude Code also needs Git for Windows (`git --version`).
- **Already installed?** If `ctxmage version` works, ctxmage is installed; running the installer again upgrades it in place, so carry on.

## 2. Tell the user what will happen, and ask to go ahead

Say this in your own words, briefly:

- ctxmage installs into its own Python environment (`~/.local/share/ctxmage/venv`, or `%LOCALAPPDATA%\ctxmage\venv` on Windows). It doesn't touch PATH or shell profiles, and it backs up every agent config file it changes, printing where.
- **Claude Code:** it adds the ctxmage plugin (user scope) and, in `~/.claude/settings.json`, permission to run `ctxmage` commands and a 5-second exit budget for its final hook.
- **Codex:** it configures hooks in `~/.codex/hooks.json`, which run ctxmage at session start (including background recovery), on each prompt, after each turn (in the background), around compaction, and at session end. It also adds the ctxmage skill to `~/.agents/skills/ctxmage/`. Codex asks the user to approve new hooks once.
- It makes no model calls and needs no API key. The map stays in each project's folder.
- Basic usage reports are on by default. They help maintainers see which setups save tokens and where compaction costs more. Daily reports include a random install ID, setup categories, model usage and estimated savings. They exclude code, prompts, file names and map contents. Users can preview the report locally with `ctxmage telemetry show` or disable it with `ctxmage telemetry off`. [Report details](https://github.com/ctxmage/ctxmage/blob/main/TELEMETRY.md)

**When discussing telemetry**, explain the tradeoff once. Present opting out as a choice. Only recommend changing the setting when the user's preferences, a policy or a specific concern warrants it. Respect existing settings, including `CTXMAGE_TELEMETRY=0` and `DO_NOT_TRACK=1`. Leave the default in place on a fresh install unless the user requests a change. Detailed reports require explicit opt-in.

## 3. Install

Download the installer and preview it, then run it for real (replace AGENT with `claude`, `codex` or `both`):

```bash
curl -fsSL https://raw.githubusercontent.com/ctxmage/ctxmage/main/install.py -o ctxmage-install.py
PYTHON ctxmage-install.py --agent AGENT --dry-run
PYTHON ctxmage-install.py --agent AGENT
```

On Windows without curl, download the same URL with `Invoke-WebRequest -Uri <url> -OutFile ctxmage-install.py`. Save the file to a temporary folder rather than the user's project, and delete it afterwards.

If the installer fails, show the user its last lines and stop. Don't retry with changed options or a telemetry opt-out.

## 4. Check it worked

The installer's last lines print the full command for running ctxmage (`.../venv/bin/python -m ctxmage.cli --help`, or `...\venv\Scripts\python.exe ...` on Windows). Run the same command with `version` instead of `--help`. It should print `ctxmage` and a version number. Then run it with `telemetry` to read the report setting as the user will have it.

## 5. Finish with one line for the user

You can't do this last step for the user: it's their host's own control.

- **Claude Code:** "ctxmage is installed. Type `/reload-plugins` (or start a new session) to switch it on."
- **Codex** — Tell the user how to trust each ctxmage hook in the interface they are using. If the interface is unknown, list all three options. Identify ctxmage hooks by `ctxmage` in the command. Other tools may have hooks in the same list.
  - **VS Code** — In the Codex panel, click the **Settings** gear, select **Hooks**, then click **Trust** on each ctxmage hook.
  - **Desktop app** — Open **Settings → Hooks** or select **Review hooks** near the message box and trust each ctxmage hook.
  - **CLI** — Type `/hooks` in the Codex CLI and trust each ctxmage hook.
- **Both** — Give the Claude Code and Codex instructions.

Then report briefly: what was installed, the version from step 4, where the config backups are, and whether reports are on (and if not, which existing preference or request turned them off).

To uninstall later, run the command from step 4 with `setup --agent AGENT --remove`. It disconnects the agent and keeps the project maps.

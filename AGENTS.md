# Installing ctxmage for a user

When a user asks you to install ctxmage, follow [AGENT_INSTALL.md](AGENT_INSTALL.md). It covers the checks, what to tell the user, the telemetry defaults you must keep, the install itself, how to check it, and the one step the user finishes.

See [README.md](README.md) for setup and [TELEMETRY.md](TELEMETRY.md) for the report contents, timing, and opt-out controls.

# Changing ctxmage

If you are a coding agent working on this repository, these rules apply alongside whatever the person you work for asks.

## Keep README.md, TESTING.md and TELEMETRY.md focused on current use

Keep release history, migration narratives, individual bug reports and test results in release notes, issues or pull requests. Update the relevant instructions in place. Avoid appending a section for each change.

- README.md helps people decide whether to use ctxmage, install it and use it.
- TESTING.md helps people choose, run and interpret checks. Include prerequisites, commands and what each check verifies. Put scenario details in the tests.
- TELEMETRY.md explains what ctxmage sends, when it sends reports, what stays private and how users can inspect reports or opt out.

### README.md is the front page

- Change it only when what a user does or sees changes: a new command, a changed default they would notice, a new requirement.
- Keep the change to the shortest wording that tells the reader what they need. One sentence is usually enough.
- Put how something works in the code's docstrings, and why it changed in the commit message or pull request.
- Do not add benchmark results, internal mechanics, other agents' configuration keys, or notes on edge cases unless a user has to act on them.

### Keep telemetry documentation in sync

Change [TELEMETRY.md](TELEMETRY.md) and [telemetry/schema.json](telemetry/schema.json) only together with the code that sends the report. Describe those changes in the pull request.

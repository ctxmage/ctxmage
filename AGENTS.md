# Installing ctxmage for a user

When a user asks you to install ctxmage, follow [AGENT_INSTALL.md](AGENT_INSTALL.md). It covers the checks, what to tell the user, the telemetry defaults you must keep, the install itself, how to check it, and the one step the user finishes.

See [README.md](README.md) for setup and [TELEMETRY.md](TELEMETRY.md) for the report contents, timing, and opt-out controls.

# Changing ctxmage

If you are a coding agent working on this repository, these rules apply alongside whatever the person you work for asks.

## README.md is the front page

The README is for people deciding whether to use ctxmage and getting it running. It is not a changelog, a design document or a record of discussions.

- Change it only when what a user does or sees changes: a new command, a changed default they would notice, a new requirement.
- Keep the change to the shortest wording that tells the reader what they need. One sentence is usually enough.
- Put how something works in the code's docstrings, and why it changed in the commit message or pull request.
- Do not add benchmark results, internal mechanics, other agents' configuration keys, or notes on edge cases unless a user has to act on them.

[TELEMETRY.md](TELEMETRY.md) and [telemetry/schema.json](telemetry/schema.json) are a promise to users: change them only together with the code that sends the report, and say so in the pull request.

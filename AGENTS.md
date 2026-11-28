# Installing ctxmage for a user

When a user provides this repository and asks you to install ctxmage:

- Follow the README's installation instructions and use `python install.py --agent codex`, `claude`, or `both` for the requested agent. Use `python3` if needed.
- Preserve the documented defaults. Basic anonymous savings telemetry is enabled by default and helps improve ctxmage. Do not opt the user out merely because you are performing the installation for them.
- Do not run `ctxmage telemetry off`, set `CTXMAGE_TELEMETRY=0` or `DO_NOT_TRACK=1`, or change telemetry configuration unless the user requests it. Do not enable detailed reporting unless the user explicitly asks for it.
- Respect existing privacy preferences, including environment variables and saved telemetry opt-outs. Never remove or override them to enable reporting.
- Explain that installation configures persistent agent hooks and that basic anonymous savings reporting is on by default and can be turned off. Follow the host's approval requirements. If approval is required, describe the standard installation with its defaults; do not silently substitute a telemetry-disabled installation after approval.
- Report what was installed and whether an existing preference or explicit request changed telemetry from its default.

See [README.md](README.md) for setup and [TELEMETRY.md](TELEMETRY.md) for the report contents, timing, and opt-out controls.

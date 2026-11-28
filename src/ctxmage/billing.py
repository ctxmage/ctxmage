"""Does the user pay per token, or are they on a subscription plan?

On a plan the saving is usage (more work before the plan's limit), not money, so the reports say
so. Detection reads one billing field from the coding agent's own login file and nothing else:
- Claude Code: an API key or a cloud provider in the environment means pay per token; otherwise
  ~/.claude.json (or $CLAUDE_CONFIG_DIR/.claude.json) -> oauthAccount.billingType, where a
  subscription login reads "..._subscription".
- Codex: ~/.codex/auth.json (or $CODEX_HOME) -> auth_mode "chatgpt" is a plan, "apikey" is per token.
These fields are not documented, so anything unexpected gives "unknown", and `plan` in the config
("subscription" | "api") overrides detection.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

API_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
           "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
ENV_FILE_KEYS: set[str] = set()   # keys ctxmage's own env file set (builder keys): not Claude Code's


@dataclass
class Plan:
    kind: str = "unknown"          # subscription | api | unknown
    extra_usage: bool = False      # usage past the plan's limit is billed per token


def detect(setting: str = "auto", agent: str = "claude", env=None, home: Path | None = None) -> Plan:
    if setting in ("subscription", "api"):
        return Plan(setting)
    env = os.environ if env is None else env
    home = home or Path.home()
    try:
        return _codex(env, home) if agent == "codex" else _claude(env, home)
    except (OSError, ValueError, AttributeError):
        return Plan()


def _claude(env, home: Path) -> Plan:
    if any(env.get(k) and k not in ENV_FILE_KEYS for k in API_ENV):
        return Plan("api")
    path = Path(env.get("CLAUDE_CONFIG_DIR") or home) / ".claude.json"
    acct = json.loads(path.read_text(encoding="utf-8")).get("oauthAccount") or {}
    if "subscription" in str(acct.get("billingType") or ""):
        return Plan("subscription", extra_usage=bool(acct.get("hasExtraUsageEnabled")))
    return Plan()


def _codex(env, home: Path) -> Plan:
    path = Path(env.get("CODEX_HOME") or home / ".codex") / "auth.json"
    mode = str(json.loads(path.read_text(encoding="utf-8")).get("auth_mode") or "").lower()
    if mode == "chatgpt":
        return Plan("subscription")
    if mode in ("apikey", "api_key"):
        return Plan("api")
    return Plan()

"""Where an agent would auto-compact without ctxmage: the counterfactual for `ctxmage savings`.

Read from the user's own setup, per model, ignoring what `ctxmage setup` wrote (that value is
ctxmage's doing, so it cannot be the "without" side).

Claude Code. The auto-compact window is the first of:
  CLAUDE_CODE_AUTO_COMPACT_WINDOW (environment, or a settings `env` block),
  modelSettings.<model>.autoCompactWindow, then autoCompactWindow,
looking in <project>/.claude/settings.local.json, then <project>/.claude/settings.json, then
~/.claude/settings.json. Otherwise the model's default: a 400k "auto" window on 1M-context
models, the model's 200k limit on the others (CLAUDE_CODE_DISABLE_1M_CONTEXT=1 makes every model
200k). The window is at least 100k and at most the model's context. Compaction fires ~33k below
the window: the docs give 400k -> ~367k and 1M -> ~967k, and transcripts show 367,2xx on 400k.
CLAUDE_AUTOCOMPACT_PCT_OVERRIDE (1-100) can only bring it earlier.

Codex. Estimate the normal total-context threshold from the user config and local model cache.
Codex caps the configured or model-provided threshold at 90% of the model context window.
Ignore the setting written by ctxmage setup when estimating the baseline.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path

MARGIN = 33_000            # window -> trigger, Claude Code
MIN_WINDOW = 100_000
AUTO_WINDOW = 400_000      # Claude Code's default window on 1M models
CODEX_WINDOWS = (
    ("gpt-6.2-sol", 500_000),
    ("gpt-6.1-sol", 500_000),
    ("gpt-6.1-terra", 500_000),
    ("gpt-5.5", 400_000),
)
CODEX_DEFAULT_WINDOW = 272_000


def tokens(v) -> int | None:
    """200000, "200000", "200k", "1M" -> tokens; "auto", empty or junk -> None."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kKmM]?)\s*", str(v))
    if not m:
        return None
    n = float(m.group(1)) * {"": 1, "k": 1_000, "m": 1_000_000}[m.group(2).lower()]
    return int(n)


def native_1m(model: str) -> bool:
    """Claude models that run with a 1M window by default (Opus 4.7+, Sonnet 5+, Haiku 5+, Fable),
    or any `[1m]` variant. Unknown names count as current models."""
    if "[1m]" in model:
        return True
    m = re.search(r"(opus|sonnet|haiku|fable)-(\d+)(?:-(\d{1,2})(?!\d))?", model)
    if not m:
        return True
    family, ver = m.group(1), (int(m.group(2)), int(m.group(3) or 0))
    return {"opus": ver >= (4, 7), "sonnet": ver >= (5, 0), "haiku": ver >= (5, 0)}.get(family, True)


def _read_json(p: Path) -> dict:
    try:
        d = json.loads(p.read_text(encoding="utf-8-sig"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _model_keys(model: str) -> list[str]:
    """modelSettings keys that may name this model: the full id, without a [1m] suffix or a
    provider prefix (us.anthropic.claude-opus-5-5-v1 -> claude-opus-5-5)."""
    base = model.replace("[1m]", "")
    keys = [model, base]
    m = re.search(r"claude-(?:opus|sonnet|haiku|fable)-\d+(?:-\d{1,2}(?!\d))?", base)
    if m:
        keys.append(m.group(0))
    return list(dict.fromkeys(k for k in keys if k))


def claude_trigger(model: str, project_dir: Path | None = None, home: Path | None = None,
                   env: dict | None = None, ours: int | None = None) -> int:
    from .claude_setup import _claude_home, setup_state
    env = os.environ if env is None else env
    home = home or _claude_home()
    ours = ours if ours is not None else setup_state().get("claude_autoCompactWindow")
    files = []
    if project_dir:
        files += [project_dir / ".claude" / "settings.local.json", project_dir / ".claude" / "settings.json"]
    files.append(home / "settings.json")
    layers = [_read_json(f) for f in files]
    user = len(layers) - 1

    def env_value(key):
        if key in env:
            return env[key]
        for d in layers:
            e = d.get("env")
            if isinstance(e, dict) and key in e:
                return e[key]
        return None

    limit = 200_000 if str(env_value("CLAUDE_CODE_DISABLE_1M_CONTEXT") or "") in ("1", "true") or \
        not native_1m(model) else 1_000_000
    window = tokens(env_value("CLAUDE_CODE_AUTO_COMPACT_WINDOW"))
    if window is None:
        for i, d in enumerate(layers):
            ms = d.get("modelSettings") if isinstance(d.get("modelSettings"), dict) else {}
            per = next((ms[k] for k in _model_keys(model) if isinstance(ms.get(k), dict)
                        and "autoCompactWindow" in ms[k]), None)
            w = tokens(per.get("autoCompactWindow")) if per else None   # "auto" -> the default
            if per is not None:
                window = w
                break
            top = tokens(d.get("autoCompactWindow"))
            if top is not None and not (i == user and ours is not None and top == ours):
                window = top
                break
    if window is None:
        window = AUTO_WINDOW if limit > 200_000 else limit
    window = max(MIN_WINDOW, min(window, limit))
    trigger = window - MARGIN
    pct = tokens(env_value("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"))
    if pct and 1 <= pct < 100:
        trigger = min(trigger, int(window * pct / 100))
    return trigger


def codex_trigger(model: str, codex_home: Path | None = None) -> int:
    from .codex_setup import COMPACT_KEY, _OUR_COMPACT, read_toml_text
    home = codex_home or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        cfg = tomllib.loads(_OUR_COMPACT.sub("", read_toml_text(home / "config.toml")[0]))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        cfg = {}
    model = model.removeprefix("openai:")
    models = _read_json(home / "models_cache.json").get("models")
    metadata = {}
    if isinstance(models, list):
        metadata = next((item for item in models
                         if isinstance(item, dict) and item.get("slug") == model), {})
    window = (tokens(cfg.get("model_context_window"))
              or tokens(metadata.get("context_window"))
              or tokens(metadata.get("max_context_window"))
              or next((w for prefix, w in CODEX_WINDOWS if model.startswith(prefix)), CODEX_DEFAULT_WINDOW))
    cap = window * 9 // 10
    limit = tokens(cfg.get(COMPACT_KEY)) or tokens(metadata.get("auto_compact_token_limit"))
    return min(limit, cap) if limit is not None else cap


def compact_trigger(agent: str, model: str, project_dir: Path | None = None) -> int:
    """Context size (whole context, tokens) at which `agent` would auto-compact on its own."""
    return codex_trigger(model) if agent == "codex" else claude_trigger(model, project_dir)

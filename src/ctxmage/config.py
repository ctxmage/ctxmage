"""Settings: defaults < add-on defaults < <project>/.ctxmage/config.toml < CTXMAGE_* env vars.

The public defaults are deliberately not the most tuned values: the map is built and the reset
hint shows later in a session, and the restore file is smaller. An installed add-on can ship its
own defaults through the "ctxmage.defaults" entry-point group (a dict of setting -> value)."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path


@dataclass
class Config:
    backend: str = "auto"                         # auto | local | any installed backend (auto: best installed, else local)
    rehydrate_budget: int = 2000                  # tokens; SessionStart context is capped at 10k chars
    rehydrate_max_chars: int = 9500
    restore_file_budget: int = 3000               # tokens; the fuller restore written to restore.md
    nudge_threshold: int = 200000                 # context tokens before the reset hint shows
    compact_window: int = 200_000                 # auto-compact window `ctxmage setup` writes (whole context, tokens)
    build_min_tokens: int = 50000                 # Stop hook builds only past this conversation size; 0 = every turn
    main_model: str = "claude-opus-5-5"           # for counterfactual pricing when the transcript lacks it
    restore_on_compact: bool = True               # after any compact, add the map-selected context
    steer_compact: bool = True                    # feed the map to the built-in /compact as instructions
    compact_summary: str = "short"                # short | minimal (one sentence: rely on the map + recall)
    timeout_s: float = 60.0
    plan: str = "auto"                            # auto | subscription | api: how stats/savings word the saving
    star_hint: bool = True                        # one line asking for a GitHub star, once, after a clear saving
    report_details: bool = False                  # stats/savings show the full breakdown, as with --details
    # counterfactual ("without the map") assumptions used by `ctxmage savings`
    compact_at: int = 0                           # tokens where the agent would auto-compact; 0 = read its settings (compact_point.py)
    compacted_tokens: int = 25_000                # context size right after an auto-compact
    compact_output_tokens: int = 4_000            # summary tokens the compaction call writes
    # config.toml keys ctxmage itself doesn't use, passed on to installed add-ons (backends, builders)
    extra: dict = field(default_factory=dict)


DEFAULTS_GROUP = "ctxmage.defaults"


def addon_defaults() -> dict:
    """Setting defaults from installed add-ons, in entry-point name order. A broken one is skipped."""
    from importlib.metadata import entry_points
    out: dict = {}
    for ep in sorted(entry_points(group=DEFAULTS_GROUP), key=lambda e: e.name):
        try:
            v = ep.load()
        except Exception:
            continue
        if isinstance(v, dict):
            out.update(v)
    return out


def load_config(store_dir: Path) -> Config:
    cfg = Config()
    f = store_dir / "config.toml"
    data = tomllib.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    known = {fl.name for fl in fields(Config)} - {"extra"}
    cfg.extra = {k: v for k, v in data.items() if k not in known}
    defaults = {k: v for k, v in addon_defaults().items() if k in known}
    for fl in fields(Config):
        if fl.name == "extra":
            continue
        v = os.environ.get(f"CTXMAGE_{fl.name.upper()}", data.get(fl.name, defaults.get(fl.name)))
        if v is None:
            continue
        typ = type(getattr(cfg, fl.name))
        if typ is bool and isinstance(v, str):
            v = v.lower() in ("1", "true", "yes", "on")
        setattr(cfg, fl.name, typ(v))
    return cfg


MIN_FREE = 40_000  # minimum useful space reclaimed by a compaction, in tokens
MIN_COMPACT_TOKENS = 100_000   # Claude Code refuses a smaller auto-compact window; Codex gets the same floor


def install_compact_tokens(*, codex: bool = False) -> int:
    """The auto-compact window `ctxmage setup` writes into the agents: compact_window from the
    built-in default, an add-on's default, or CTXMAGE_COMPACT_WINDOW, never below MIN_COMPACT_TOKENS.
    Claude counts total context. Codex counts growth after the carried prefix,
    so its default excludes the typical 70K prefix."""
    v = os.environ.get("CTXMAGE_COMPACT_WINDOW") or addon_defaults().get("compact_window")
    default = 130_000 if codex else Config().compact_window
    return max(MIN_COMPACT_TOKENS, int(v or default))

"""Settings: defaults < <project>/.ctxmage/config.toml < CTXMAGE_* env vars."""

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
    restore_file_budget: int = 5000     # tokens; the fuller restore written to restore.md
    nudge_threshold: int = 60000                  # context tokens before the reset hint shows
    build_min_tokens: int = 30000                 # Stop hook builds only past this conversation size; 0 = every turn
    main_model: str = "claude-opus-5-5"           # for counterfactual pricing when the transcript lacks it
    restore_on_compact: bool = True               # after any compact, add the map-selected context
    steer_compact: bool = True                    # feed the map to the built-in /compact as instructions
    compact_summary: str = "short"                # short | minimal (one sentence: rely on the map + recall)
    timeout_s: float = 60.0
    plan: str = "auto"                            # auto | subscription | api: how stats/savings word the saving
    report_details: bool = False                  # stats/savings show the full breakdown, as with --details
    # counterfactual ("without the map") assumptions used by `ctxmage savings`
    context_window: int = 1_000_000               # main model's window in Claude Code
    auto_compact_at: float = 0.92                 # fraction of the window where auto-compact fires
    compacted_tokens: int = 25_000                # context size right after an auto-compact
    compact_output_tokens: int = 4_000            # summary tokens the compaction call writes
    # config.toml keys ctxmage itself doesn't use, passed on to installed add-ons (backends, builders)
    extra: dict = field(default_factory=dict)


def load_config(store_dir: Path) -> Config:
    cfg = Config()
    f = store_dir / "config.toml"
    data = tomllib.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    known = {fl.name for fl in fields(Config)} - {"extra"}
    cfg.extra = {k: v for k, v in data.items() if k not in known}
    for fl in fields(Config):
        if fl.name == "extra":
            continue
        v = os.environ.get(f"CTXMAGE_{fl.name.upper()}", data.get(fl.name))
        if v is None:
            continue
        typ = type(getattr(cfg, fl.name))
        if typ is bool and isinstance(v, str):
            v = v.lower() in ("1", "true", "yes", "on")
        setattr(cfg, fl.name, typ(v))
    return cfg

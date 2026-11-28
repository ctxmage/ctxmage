"""List prices and token usage records, shared by the reports and by any map builder.

`PRICING.cost(key, ...)` prices tokens for a model key such as "anthropic:claude-opus-5-5"
(or a bare Claude model id) from pricing.json. `Usage` is what a builder returns for each model
call it makes, so the build cost shows up in the ledger and in `ctxmage stats --details`.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from importlib import resources


@dataclass
class Usage:
    provider: str
    model: str
    input_tokens: int = 0          # uncached
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    usd: float | None = None
    latency_s: float = 0.0
    error: str = ""
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


class Pricing:
    """USD per 1M tokens, from pricing.json (list prices)."""

    def __init__(self, table: dict | None = None):
        if table is None:
            table = json.loads(resources.files("ctxmage").joinpath("pricing.json").read_text(encoding="utf-8"))
        self.table = table

    def rates(self, key: str) -> dict | None:
        r = self.table.get(key)
        if r is None and ":" not in key:
            r = self.table.get(f"anthropic:{key}")
        if r is None and key.startswith("bedrock:"):
            # Claude in Amazon Bedrock, global endpoint: same list price as the Claude API.
            # Regional endpoints add 10%; set CTXMAGE_BEDROCK_PRICE_MULT=1.1 for those.
            base = self.table.get("anthropic:" + _bedrock_base_id(key.removeprefix("bedrock:")))
            if base is not None:
                mult = float(os.environ.get("CTXMAGE_BEDROCK_PRICE_MULT", "1.0"))
                r = {k: v * mult for k, v in base.items() if isinstance(v, (int, float))}
        return r

    def cost(self, key: str, *, input_tokens=0, cache_read=0, cache_write=0, cache_write_1h=0,
             output_tokens=0) -> float | None:
        p = self.rates(key)
        if p is None:
            return None
        cw5 = p.get("cache_write", p["input"] * 1.25)
        # Claude Code bills 1-hour cache writes at the 5-minute rate in its own total_cost_usd
        # (measured on the ab benchmark: within 1% of it; the published 2x rate overstates by 10-14%).
        # Set CTXMAGE_CACHE_1H_PUBLISHED=1 to price them at the published 1-hour rate (2x input).
        if os.environ.get("CTXMAGE_CACHE_1H_PUBLISHED") == "1":
            cw1h = p.get("cache_write_1h", p["input"] * 2.0)
        else:
            cw1h = cw5
        return (input_tokens * p["input"] + cache_read * p.get("cache_read", p["input"] * 0.1)
                + (cache_write - cache_write_1h) * cw5 + cache_write_1h * cw1h
                + output_tokens * p["output"]) / 1e6


PRICING = Pricing()


GEO_PREFIXES = ("global.", "us.", "eu.", "apac.", "jp.", "au.")


def _bedrock_base_id(model: str) -> str:
    """'global.anthropic.claude-haiku-5-5' -> 'claude-haiku-5-5' (for pricing)."""
    for g in GEO_PREFIXES:
        model = model.removeprefix(g)
    return model.removeprefix("anthropic.")

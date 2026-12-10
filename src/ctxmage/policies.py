"""Compare context policies on real sessions, re-simulated from their token growth.

Policies:
  compact      carry the whole conversation; auto-compact when base + conversation reaches the
               point the user's Claude Code settings give (cfg.compact_at overrides), leaving
               cfg.compacted_tokens; the compaction call reads the history and writes a summary
  map@T        keep the map updated after every turn (Haiku, paid for every segment) and reset
               (/ctxmage:map-reset + /clear) whenever the conversation passes T tokens, leaving
               `restore` tokens (restore + recall output)

Growth is taken from the real session: per main call, conversation delta = context - previous
context. Where the real session compacted (a >40% drop), the growth across the drop is unknown
and counted as zero. Cache state follows the real call (cold when it wrote >50% of its context).
Costs cover the conversation part of each call (above the fixed base, which every policy pays
the same) and the policy's own one-off costs. Output tokens are the same for every policy and
left out. Long-context surcharges are not modelled (see pricing.json).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .compact_point import compact_trigger
from .config import Config
from .pricing import PRICING
from .transcript import api_calls, extract_turns, read_new

BUILD_USD_PER_SEGMENT = 0.0018   # measured: $0.0126 for 7 segments (12k-char segments, Haiku 5.5)


@dataclass
class PolicyRun:
    policy: str
    session: str
    calls: int = 0
    usd: float = 0.0
    tokens: int = 0              # conversation tokens sent, summed over calls
    events: int = 0              # compactions or resets
    restored_calls: int = 0      # calls that ran on a summary/restore instead of full history
    one_off_usd: float = 0.0
    peak: int = 0


def growth(transcript: Path) -> tuple[list[tuple[int, bool, bool]], int]:
    """[(delta, cold, writes_1h)] per main call, and the session base."""
    entries, _ = read_new(transcript, 0)
    main = [c for c in api_calls(entries) if not c.sidechain]
    if not main:
        return [], 0
    base = main[0].context_tokens
    out, prev = [], 0
    for c in main:
        conv = max(0, c.context_tokens - base)
        d = conv - prev if conv >= 0.6 * prev else 0
        cold = c.cache_creation_input_tokens > 0.5 * max(1, c.context_tokens)
        out.append((max(0, d), cold, c.cache_write_1h > 0))
        prev = conv
    return out, base


def simulate(steps, base: int, cfg: Config, *, policy: str, threshold: int = 0, restore: int = 5000,
             segments: int = 0, session: str = "") -> PolicyRun:
    p = PRICING.rates(f"anthropic:{cfg.main_model}")
    cr, cw5, cw1h, outp = (p["cache_read"] / 1e6, p.get("cache_write", p["input"] * 1.25) / 1e6,
                           p.get("cache_write_1h", p["input"] * 2) / 1e6, p["output"] / 1e6)
    r = PolicyRun(policy, session, calls=len(steps))
    limit = (cfg.compact_at or compact_trigger("claude", cfg.main_model)) - base
    carried, rewrite, restored = 0, False, False
    if policy.startswith("map"):
        r.one_off_usd += segments * BUILD_USD_PER_SEGMENT
    for i, (d, cold, h1) in enumerate(steps):
        cw = cw1h if h1 else cw5
        carried += d
        if cold or rewrite:
            r.usd += carried * cw
        else:
            r.usd += (carried - d) * cr + d * cw
        rewrite = False
        r.tokens += carried
        r.peak = max(r.peak, carried)
        r.restored_calls += 1 if restored else 0
        last = i == len(steps) - 1
        if policy == "compact" and carried >= limit and not last:
            r.one_off_usd += carried * cr + cfg.compact_output_tokens * outp
            carried, rewrite, restored = cfg.compacted_tokens, True, True
            r.events += 1
        elif policy.startswith("map") and carried >= threshold and not last:
            carried, rewrite, restored = restore, True, True
            r.events += 1
    r.usd += r.one_off_usd
    return r


def compare(transcripts: list[Path], cfg: Config, thresholds: list[int], restore: int) -> list[list[PolicyRun]]:
    out = []
    for t in transcripts:
        steps, base = growth(t)
        if len(steps) < 5:
            continue
        entries, _ = read_new(t, 0)
        turns, open_turn = extract_turns(entries)
        segs = sum(len(x.parts()) for x in turns + ([open_turn] if open_turn else []))
        runs = [simulate(steps, base, cfg, policy="compact", session=t.stem)]
        runs += [simulate(steps, base, cfg, policy=f"map@{th // 1000}k", threshold=th, restore=restore,
                          segments=segs, session=t.stem) for th in thresholds]
        out.append(runs)
    return out


def format_compare(rows: list[list[PolicyRun]], cfg: Config, restore: int) -> str:
    if not rows:
        return "ctxmage policies: no sessions."
    names = [r.policy for r in rows[0]]
    lines = [f"Policies re-simulated on {len(rows)} real sessions ({sum(r[0].calls for r in rows):,} main calls), "
             f"{cfg.main_model}, auto-compact at ~{(cfg.compact_at or compact_trigger('claude', cfg.main_model)) // 1000}k; "
             f"map restore ~{restore:,} tokens", ""]
    hdr = (f"{'policy':<14}{'$ total':>9}{'vs compact':>12}{'conv tokens sent':>18}{'vs compact':>12}"
           f"{'resets':>8}{'calls on restore':>18}{'$ one-off':>11}")
    lines += [hdr, "-" * len(hdr)]
    base_usd = sum(r[0].usd for r in rows)
    base_tok = sum(r[0].tokens for r in rows)
    for k, name in enumerate(names):
        usd = sum(r[k].usd for r in rows)
        tok = sum(r[k].tokens for r in rows)
        ev = sum(r[k].events for r in rows)
        rc = sum(r[k].restored_calls for r in rows) / max(1, sum(r[k].calls for r in rows))
        one = sum(r[k].one_off_usd for r in rows)
        lines.append(f"{name:<14}{usd:>9.2f}{(usd / base_usd - 1) * 100 if base_usd else 0:>+11.0f}%"
                     f"{tok:>18,}{(tok / base_tok - 1) * 100 if base_tok else 0:>+11.0f}%"
                     f"{ev:>8}{rc * 100:>17.0f}%{one:>11.2f}")
    lines += ["", "Per session ($ total; resets in brackets):",
              f"{'session':<10}{'calls':>6}{'peak conv':>11}" + "".join(f"{n:>16}" for n in names)]
    for r in sorted(rows, key=lambda x: -x[0].peak):
        lines.append(f"{r[0].session[:8]:<10}{r[0].calls:>6}{r[0].peak:>11,}"
                     + "".join(f"{f'{x.usd:.2f} ({x.events})':>16}" for x in r))
    lines += ["", "Conversation part only (the fixed base and output tokens are the same for every policy). "
              "map one-off = Haiku builder on every turn; compact one-off = the compaction calls."]
    return "\n".join(lines)

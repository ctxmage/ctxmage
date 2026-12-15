"""With-map vs without-map cost, per restored session.

For each restore, the calls that followed are replayed from the transcript. A restore is
either a /ctxmage:map-reset + /clear (the new session) or a compact (the same session, from the
compact until the next one):

  actual   = every API call as billed (input, cache read, cache write 5m/1h, output)
  without  = the same calls, each also carrying the history that was dropped at the reset

The dropped history is `ctx_before - c0`: the old session's last context minus the new
session's first context (system prompt, tools, CLAUDE.md and the injected map are in both).
It is billed per call as a cache read when the real call hit a warm cache, and as a cache
write when the real call missed it (a long pause; the old prefix would have expired too).
If the larger context would have crossed the auto-compact point, one compaction call is
charged and the without-map context continues from `compacted_tokens`.

Compact restores also report `usd_compact`: Claude Code's own summarising call (the history
read once as a cache read plus the summary written), which never appears in the transcript, so
it is estimated. It is kept as its own line because it is avoidable: an integration that swapped
the history for the map directly would not need it.

Assumptions (all in Config): Claude would have done the same work either way; subagent
calls are identical in both; long-context surcharges are not modelled.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path

from .compact_point import compact_trigger
from .config import Config
from .pricing import PRICING
from .store import Store
from . import transcript_codex
from .transcript import Call, api_calls, read_new


@dataclass
class SessionSavings:
    session: str
    from_session: str
    calls: int = 0
    dropped_tokens: int = 0
    restored_tokens: int = 0              # injected map context (estimate)
    tokens_actual: int = 0                # input-side tokens sent, all calls
    tokens_without: int = 0
    usd_actual: float = 0.0
    usd_without: float = 0.0
    usd_map: float = 0.0                  # Haiku building the map (both sessions)
    usd_compact: float = 0.0              # Claude Code's summarising call (compact restores, estimated)
    mode: str = "clear"
    compactions_avoided: int = 0
    cold_calls: int = 0                   # calls that missed the cache
    compact_at: int = 0                   # where the agent would have auto-compacted without the map
    note: str = ""
    model_usage: dict = field(default_factory=dict)
    per_call: list[dict] = field(default_factory=list)

    @property
    def usd_saved(self) -> float:
        return self.usd_without - self.usd_actual - self.usd_map - self.usd_compact

    def to_dict(self) -> dict:
        d = asdict(self)
        d["usd_saved"] = self.usd_saved
        return d


def _price(c: Call, model: str) -> float:
    return PRICING.cost(model, input_tokens=c.input_tokens, cache_read=c.cache_read_input_tokens,
                        cache_write=c.cache_creation_input_tokens, cache_write_1h=c.cache_write_1h,
                        output_tokens=c.output_tokens) or 0.0


def _record_call(out: dict, call: Call, extra: int, actual: float, without: float) -> None:
    # Group by observed model, never the fallback used for pricing.
    usage = out["model_usage"].setdefault(call.model or "", {
        "calls": 0, "tokens_with": 0, "tokens_without": 0, "output_tokens": 0,
        "usd_with": 0.0, "usd_without": 0.0,
    })
    usage["calls"] += 1
    usage["output_tokens"] += call.output_tokens
    usage["tokens_with"] += call.context_tokens
    usage["tokens_without"] += call.context_tokens + extra
    usage["usd_with"] += actual
    usage["usd_without"] += without
    out["tokens_actual"] += call.context_tokens
    out["tokens_without"] += call.context_tokens + extra
    out["usd_actual"] += actual
    out["usd_without"] += without


def replay(calls: list[Call], ctx_before: int, cfg: Config, model_default: str,
           compact_at: int | None = None) -> dict:
    """Core counterfactual over one session's calls. `compact_at`: where the agent would have
    auto-compacted without the map (default: cfg.compact_at, else the Claude Code settings)."""
    main = [c for c in calls if not c.sidechain]
    side = [c for c in calls if c.sidechain]
    out = {"calls": len(calls), "tokens_actual": 0, "tokens_without": 0, "usd_actual": 0.0,
           "usd_without": 0.0, "compactions_avoided": 0, "cold_calls": 0, "dropped": 0, "per_call": [],
           "compact_at": 0, "model_usage": {}}
    c0 = main[0].context_tokens if main else 0
    extra = out["dropped"] = max(0, ctx_before - c0) if main else 0
    if compact_at is None and main:
        compact_at = cfg.compact_at or compact_trigger("claude", main[0].model or model_default)
    out["compact_at"] = compact_at
    for i, c in enumerate(main):
        model = c.model or model_default
        actual = _price(c, model)
        without = actual
        if extra and c.context_tokens + extra > compact_at:
            # without the map Claude Code would have auto-compacted before this call
            out["compactions_avoided"] += 1
            without += PRICING.cost(model, cache_read=c.context_tokens + extra,
                                    output_tokens=cfg.compact_output_tokens) or 0.0
            extra = max(0, cfg.compacted_tokens - c0)
        warm = i == 0 or c.cache_read_input_tokens >= 0.5 * c.context_tokens
        if not warm:
            out["cold_calls"] += 1
        if extra:
            if warm:
                without += PRICING.cost(model, cache_read=extra) or 0.0
            else:
                one_h = extra if c.cache_write_1h else 0
                without += PRICING.cost(model, cache_write=extra, cache_write_1h=one_h) or 0.0
        _record_call(out, c, extra, actual, without)
        out["per_call"].append({"i": i, "t": c.timestamp, "ctx": c.context_tokens, "ctx_without": c.context_tokens + extra,
                                "warm": warm, "usd": round(actual, 5), "usd_without": round(without, 5)})
    for c in side:
        p = _price(c, c.model or model_default)
        _record_call(out, c, 0, p, p)
    return out


def _transcript_for(rh: dict) -> Path | None:
    if rh.get("transcript_path"):
        return Path(rh["transcript_path"])
    return None


SUMMARY_MARKERS = ("This session is being continued from a previous conversation",)


def _summary_tokens(entries: list[dict]) -> int:
    """Length of the compact summary Claude Code wrote (0 if not found)."""
    for e in entries[:50]:
        if e.get("type") != "user":
            continue
        c = (e.get("message") or {}).get("content")
        text = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c or [] if isinstance(b, dict))
        if e.get("isCompactSummary") or any(m in text for m in SUMMARY_MARKERS):
            return int(len(text) / 3.6)
    return 0


def compact_call_usd(ctx_before: int, summary_tokens: int, model: str) -> float:
    return PRICING.cost(model, cache_read=ctx_before, output_tokens=summary_tokens) or 0.0


def project_savings(store: Store, cfg: Config) -> list[SessionSavings]:
    ledger = store.read_jsonl("ledger.jsonl")
    build_usd: dict[str, float] = {}
    for r in ledger:
        if r.get("kind") == "build":
            build_usd[r.get("session", "")] = build_usd.get(r.get("session", ""), 0.0) + (r.get("usd") or 0.0)
    rows = [r for r in ledger if r.get("kind") == "rehydrate"]
    charged: set[str] = set()
    cache: dict[Path, list[dict]] = {}
    out = []
    for n, rh in enumerate(rows):
        compact = rh.get("mode") == "compact"
        s = SessionSavings(rh["session"], rh.get("from_session") or "", restored_tokens=rh.get("est_tokens", 0),
                           mode="compact" if compact else "clear")
        path = _transcript_for(rh)
        if path is None or not path.exists():
            s.note = "transcript not found"
            out.append(s)
            continue
        if path not in cache:
            cache[path] = read_new(path, 0)[0]
        entries = cache[path]
        if compact:  # this compact until the next compact restore in the same transcript
            start = rh.get("entry_index", 0)
            nxt = [r.get("entry_index", 0) for r in rows[n + 1:]
                   if r.get("mode") == "compact" and _transcript_for(r) == path and r.get("entry_index", 0) > start]
            entries = entries[start: nxt[0] if nxt else None]
        calls = api_calls(entries)
        model = next((c.model for c in calls if not c.sidechain and c.model), None) or cfg.main_model
        agent = "codex" if transcript_codex.is_codex(entries) else "claude"
        at = cfg.compact_at or compact_trigger(agent, model, store.dir.parent)
        r = replay(calls, rh.get("ctx_before", 0), cfg, cfg.main_model, compact_at=at)
        s.model_usage = r["model_usage"]
        s.compact_at = at
        s.calls, s.dropped_tokens = r["calls"], r["dropped"]
        s.tokens_actual, s.tokens_without = r["tokens_actual"], r["tokens_without"]
        s.usd_actual, s.usd_without = r["usd_actual"], r["usd_without"]
        s.compactions_avoided, s.cold_calls, s.per_call = r["compactions_avoided"], r["cold_calls"], r["per_call"]
        if compact:
            s.usd_compact = compact_call_usd(rh.get("ctx_before", 0),
                                             _summary_tokens(entries) or cfg.compact_output_tokens, model)
        for sid in (s.session, s.from_session):  # map cost counted once per session across the report
            if sid and sid not in charged:
                s.usd_map += build_usd.get(sid, 0.0)
                charged.add(sid)
        if not r["calls"]:
            s.note = "no API calls yet"
        out.append(s)
    return out


def projection(entries: list[dict], restore_tokens: int, model_default: str) -> dict:
    """For a session that has not been restored: what each further call would save after a reset now."""
    main = [c for c in api_calls(entries) if not c.sidechain]
    if not main:
        return {}
    now, base = main[-1].context_tokens, main[0].context_tokens
    after = base + restore_tokens
    saved = max(0, now - after)
    model = main[-1].model or model_default
    return {"context_now": now, "context_after_reset": after, "saved_per_call_tokens": saved,
            "saved_per_call_usd": PRICING.cost(model, cache_read=saved) or 0.0, "model": model}


BUILD_USD_PER_SEGMENT = 0.00065   # measured: Haiku builder on a real session (5 segments, $0.0032)


@dataclass
class WhatIf:
    session: str
    threshold: int
    restore_tokens: int
    calls: int = 0
    resets: int = 0
    tokens_actual: int = 0
    tokens_with_map: int = 0
    usd_actual: float = 0.0
    usd_with_map: float = 0.0
    usd_map: float = 0.0
    reset_at_calls: list[int] = field(default_factory=list)

    @property
    def usd_saved(self) -> float:
        return self.usd_actual - self.usd_with_map - self.usd_map

    def to_dict(self) -> dict:
        d = asdict(self)
        d["usd_saved"] = self.usd_saved
        return d


def what_if(calls: list[Call], *, threshold: int, restore_tokens: int, model_default: str,
            map_usd: float = 0.0, session: str = "") -> WhatIf:
    """Replay a real session as if /ctxmage:map-reset + /clear had been used every time the
    context passed `threshold`. The actual session is the without-map baseline.

    With the map, a call after a reset sends `offset` fewer tokens, where offset is what the
    reset dropped (context at the reset minus the new session's base + restored map). The
    call right after each reset re-writes the new small prefix to the cache. The removed
    tokens come out of cache reads on warm calls and out of cache writes on cold ones."""
    w = WhatIf(session, threshold, restore_tokens, calls=len(calls), usd_map=map_usd)
    main = [c for c in calls if not c.sidechain]
    if not main:
        return w
    base = main[0].context_tokens
    offset, just_reset = 0, False
    for i, c in enumerate(main):
        model = c.model or model_default
        actual = _price(c, model)
        off = min(offset, max(0, c.context_tokens - base - restore_tokens))  # real compactions shrink it
        if off:
            m = Call(c.message_id, c.model, False, c.input_tokens, c.cache_read_input_tokens,
                     c.cache_creation_input_tokens, c.cache_write_1h, c.output_tokens)
            from_read = min(off, m.cache_read_input_tokens)
            m.cache_read_input_tokens -= from_read
            rest = off - from_read
            from_write = min(rest, m.cache_creation_input_tokens)
            m.cache_creation_input_tokens -= from_write
            m.cache_write_1h = max(0, m.cache_write_1h - from_write)
            m.input_tokens -= min(rest - from_write, m.input_tokens)
            if just_reset:
                # fresh session after /clear: the shared prefix (system prompt, tools, CLAUDE.md) is
                # identical across sessions and stays cached; only the injected map is written anew
                moved = min(restore_tokens, m.cache_read_input_tokens)
                m.cache_read_input_tokens -= moved
                m.cache_creation_input_tokens += moved
                if c.cache_write_1h:
                    m.cache_write_1h += moved
            with_map = _price(m, model)
        else:
            with_map = actual
        just_reset = False
        w.tokens_actual += c.context_tokens
        w.tokens_with_map += c.context_tokens - off
        w.usd_actual += actual
        w.usd_with_map += with_map
        # threshold = conversation tokens above the fixed base (system prompt, tools, memory)
        if c.context_tokens - off - base >= threshold and i < len(main) - 1:
            offset = c.context_tokens - (base + restore_tokens)
            w.resets += 1
            w.reset_at_calls.append(i)
            just_reset = True
    for c in calls:
        if c.sidechain:
            p = _price(c, c.model or model_default)
            w.tokens_actual += c.context_tokens
            w.tokens_with_map += c.context_tokens
            w.usd_actual += p
            w.usd_with_map += p
    return w


def what_if_session(transcript: Path, cfg: Config, store: Store | None = None, *,
                    threshold: int | None = None, restore_tokens: int | None = None) -> WhatIf:
    from .transcript import extract_turns
    entries, _ = read_new(transcript, 0)
    sid = transcript.stem
    turns, open_turn = extract_turns(entries)
    segments = sum(len(t.parts()) for t in turns + ([open_turn] if open_turn else []))
    ledger_usd = sum(r.get("usd") or 0.0 for r in (store.read_jsonl("ledger.jsonl") if store else [])
                     if r.get("kind") == "build" and r.get("session") == sid)
    map_usd = ledger_usd or segments * BUILD_USD_PER_SEGMENT
    return what_if(api_calls(entries), threshold=threshold or cfg.nudge_threshold,
                   restore_tokens=restore_tokens or cfg.rehydrate_budget,
                   model_default=cfg.main_model, map_usd=map_usd, session=sid)


def format_what_if(rows: list[WhatIf], cfg: Config) -> str:
    if not rows:
        return "ctxmage savings --what-if: no transcripts found."
    th = rows[0].threshold
    lines = [f"ctxmage what-if: these sessions as they ran, vs with a map reset each time context passed "
             f"{th:,} tokens (restore ~{rows[0].restore_tokens:,} tokens)", ""]
    hdr = f"{'session':<10}{'calls':>6}{'resets':>7}{'tokens as run':>15}{'with map':>13}{'$ as run':>10}{'$ with map':>12}{'$ map':>8}{'$ saved':>9}"
    lines += [hdr, "-" * len(hdr)]
    T = WhatIf("total", th, 0)
    for w in rows:
        lines.append(f"{w.session[:8]:<10}{w.calls:>6}{w.resets:>7}{w.tokens_actual:>15,}{w.tokens_with_map:>13,}"
                     f"{w.usd_actual:>10.2f}{w.usd_with_map:>12.2f}{w.usd_map:>8.3f}{w.usd_saved:>9.2f}")
        for k in ("calls", "resets", "tokens_actual", "tokens_with_map"):
            setattr(T, k, getattr(T, k) + getattr(w, k))
        for k in ("usd_actual", "usd_with_map", "usd_map"):
            setattr(T, k, getattr(T, k) + getattr(w, k))
    if len(rows) > 1:
        lines.append("-" * len(hdr))
        lines.append(f"{'total':<10}{T.calls:>6}{T.resets:>7}{T.tokens_actual:>15,}{T.tokens_with_map:>13,}"
                     f"{T.usd_actual:>10.2f}{T.usd_with_map:>12.2f}{T.usd_map:>8.3f}{T.usd_saved:>9.2f}")
    pct = (1 - T.tokens_with_map / T.tokens_actual) * 100 if T.tokens_actual else 0
    lines += ["", f"Input tokens: {pct:.0f}% fewer with the map. Map cost is the builder model "
              f"(measured where the ledger has it, else ~${BUILD_USD_PER_SEGMENT}/turn segment).",
              "Assumes the same work after each reset; does not measure whether answers stay as good "
              "(that is the benchmark's job)."]
    return "\n".join(lines)


def _short(n: float) -> str:
    for unit, div in (("B", 1e9), ("M", 1e6), ("k", 1e3)):
        if abs(n) >= div:
            return f"{n / div:.1f}{unit}"
    return f"{n:.0f}"


def summary(rows: list[SessionSavings], indent: str = "", plan: str = "api") -> list[str]:
    """The user's view: what it cost, what it would have cost, what was saved, in tokens and dollars.
    The cost with ctxmage is all-in (calls, map building, compaction calls) but not itemised."""
    rows = [r for r in rows if r.calls or not r.note]
    if not rows:
        return []
    tot = lambda k: sum(getattr(r, k) for r in rows)
    t_with, t_without = tot("tokens_actual"), tot("tokens_without")
    d_with = tot("usd_actual") + tot("usd_map") + tot("usd_compact")
    d_without = tot("usd_without")
    pct = lambda saved, base: f"{100 * saved / base:.0f}%" if base else "-"
    t_saved, d_saved = t_without - t_with, d_without - d_with
    w = 18
    return [indent + l for l in [
        f"{'':<{w}}{'tokens':>10}{('API price' if plan == 'subscription' else 'cost'):>12}",
        f"{'With ctxmage':<{w}}{_short(t_with):>10}{'$' + format(d_with, '.2f'):>12}",
        f"{'Without ctxmage':<{w}}{_short(t_without):>10}{'$' + format(d_without, '.2f'):>12}",
        f"{'Saved':<{w}}{_short(t_saved):>10}{'$' + format(d_saved, '.2f'):>12}   "
        f"{pct(t_saved, t_without)} fewer tokens, {pct(d_saved, d_without)} "
        + ("less plan usage (est.)" if plan == "subscription" else "lower cost"),
    ]]


def headline(rows: list[SessionSavings], where: str, plan=None) -> str:
    """The saving in the user's terms, all costs included: dollars when they pay per token, plan
    usage on a subscription (estimated from API prices, as cached tokens weigh less), both when unknown."""
    rows = [r for r in rows if r.calls or not r.note]
    if not rows:
        return ""
    d_with = sum(r.usd_actual + r.usd_map + r.usd_compact for r in rows)
    d_without = sum(r.usd_without for r in rows)
    saved = d_without - d_with
    kind = getattr(plan, "kind", plan) or "api"
    share = 100 * saved / d_without if d_without else 0.0
    if kind == "subscription":
        if saved <= 0:
            return f"ctxmage used about {-share:.0f}% more of your plan's usage {where} than working without it."
        lines = [f"ctxmage used about {share:.0f}% less of your plan's usage {where}, so roughly "
                 f"{d_without / d_with:.1f}x as much work before you hit your limit." if d_with else "",
                 f"At API prices that is ${d_with:.2f} instead of ${d_without:.2f} (${saved:.2f} less)."]
        if getattr(plan, "extra_usage", False):
            lines.append("Your plan bills extra usage past its limit, so beyond the limit this is real money.")
        return "\n".join(l for l in lines if l)
    if saved < 0:
        line = f"ctxmage cost ${-saved:.2f} more {where} than working without it."
    else:
        line = f"ctxmage saved ${saved:.2f} {where}" + (f" ({share:.0f}% less than without it)." if d_without else ".")
    if kind == "unknown" and saved > 0:
        line += (f"\nOn a subscription plan that is about {share:.0f}% less of your plan's usage "
                 f"(set plan = \"subscription\" or \"api\" to show one).")
    return line


STAR_URL = "https://github.com/ctxmage/ctxmage"
STAR_STATE = "star.json"                      # in the user-level state folder: shown once per machine
STAR_MIN_USD, STAR_MIN_SHARE, STAR_MIN_RESTORES = 5.0, 0.20, 3


def star_line(rows: list[SessionSavings], cfg: Config, plan=None) -> str:
    """One line asking for a GitHub star, once ever, and only after a clear saving: at least
    STAR_MIN_RESTORES restores, $STAR_MIN_USD saved at API prices and STAR_MIN_SHARE of the cost.
    Reports only, never hooks. `star_hint = false` turns it off. "" otherwise."""
    if not cfg.star_hint:
        return ""
    rows = [r for r in rows if r.calls]
    without = sum(r.usd_without for r in rows)
    saved = without - sum(r.usd_actual + r.usd_map + r.usd_compact for r in rows)
    if len(rows) < STAR_MIN_RESTORES or saved < STAR_MIN_USD or saved < STAR_MIN_SHARE * without:
        return ""
    try:
        from .telemetry import state_dir
        f = state_dir() / STAR_STATE
        if f.exists():
            return ""
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('{"shown": true}\n', encoding="utf-8")
    except OSError:
        return ""
    share = 100 * saved / without
    what = (f"about {share:.0f}% of your plan's usage" if getattr(plan, "kind", plan) == "subscription"
            else f"about ${saved:.0f} ({share:.0f}%)")
    return (f"ctxmage has saved you {what} across {len(rows)} restores. If it's useful, a star on "
            f"GitHub helps others find it: {STAR_URL} (shown once)")


def cost_breakdown(rows: list[SessionSavings], indent: str = "") -> list[str]:
    """Where the money went, with Claude Code's compaction calls on their own line."""
    rows = [r for r in rows if r.calls or not r.note]
    if not rows:
        return []
    tot = lambda k: sum(getattr(r, k) for r in rows)
    n_comp = sum(1 for r in rows if r.mode == "compact")
    actual, mapb, comp, without = tot("usd_actual"), tot("usd_map"), tot("usd_compact"), tot("usd_without")
    with_all = actual + mapb + comp
    w = 44
    _d = lambda x: f"{'$' + format(x, '.2f'):>9}"
    out = [f"Cost breakdown ({len(rows)} restore{'s' if len(rows) != 1 else ''}, {tot('calls')} calls after them):",
           f"  {'Claude Code calls, with the map (measured)':<{w}}{_d(actual)}",
           f"  {'Map building (measured)':<{w}}{_d(mapb)}"]
    if n_comp:
        lbl = f"Context compaction, {n_comp} call{'s' if n_comp != 1 else ''} (estimated)"
        out.append(f"  {lbl:<{w}}{_d(comp)}   avg ${comp / n_comp:.3f} per compact")
    out += [f"  {'-' * (w + 9)}",
            f"  {'Total with ctxmage':<{w}}{_d(with_all)}",
            f"  {'Without the map (full history carried)':<{w}}{_d(without)}",
            f"  {'Saved':<{w}}{_d(without - with_all)}"]
    if n_comp:
        out.append(f"  {'Saved if compaction were not needed':<{w}}{_d(without - actual - mapb)}"
                   f"   (compaction is {100 * comp / with_all:.1f}% of the cost with ctxmage)")
    return [indent + l for l in out]


def _points(rows: list[SessionSavings]) -> str:
    pts = sorted({r.compact_at for r in rows if r.compact_at})
    return ", ".join(f"~{p // 1000}k" for p in pts) or "unknown"


def format_report(rows: list[SessionSavings], cfg: Config, details: bool = False, plan=None) -> str:
    if not rows:
        return ("ctxmage savings: no restores yet in this project. Restores happen after each compact "
                "(automatic, or /compact) and after /ctxmage:map-reset + /clear; savings are measured "
                "on the calls that follow.")
    if not details:
        used = [r for r in rows if r.calls or not r.note]
        n = len(used)
        return "\n".join([headline(rows, "in this project", plan), "",
                          f"Over {n} restore{'s' if n != 1 else ''} ("
                          f"{sum(r.calls for r in used)} model calls after them, at API prices):", ""]
                         + summary(rows, "  ", getattr(plan, "kind", "api"))
                         + ["", "Tokens are the input tokens sent across those calls. Details: `ctxmage savings --details`."])
    lines = ["ctxmage savings: with the map vs carrying the full history (same work, list prices)", ""]
    hdr = (f"{'session':<10}{'via':>8}{'calls':>6}{'dropped':>10}{'tokens with':>13}{'without':>13}"
           f"{'$ with':>8}{'$ without':>10}{'$ map':>7}{'$ compact':>10}{'$ saved':>9}")
    lines += [hdr, "-" * len(hdr)]
    T = SessionSavings("total", "")
    for s in rows:
        if s.note and not s.calls:
            lines.append(f"{s.session[:8]:<10}{s.mode:>8}  ({s.note})")
            continue
        lines.append(f"{s.session[:8]:<10}{s.mode:>8}{s.calls:>6}{s.dropped_tokens:>10,}{s.tokens_actual:>13,}"
                     f"{s.tokens_without:>13,}{s.usd_actual:>8.2f}{s.usd_without:>10.2f}{s.usd_map:>7.3f}"
                     f"{s.usd_compact:>10.3f}{s.usd_saved:>9.2f}")
        for k in ("calls", "tokens_actual", "tokens_without", "compactions_avoided", "cold_calls"):
            setattr(T, k, getattr(T, k) + getattr(s, k))
        for k in ("usd_actual", "usd_without", "usd_map", "usd_compact"):
            setattr(T, k, getattr(T, k) + getattr(s, k))
    lines.append("-" * len(hdr))
    pct = (1 - T.tokens_actual / T.tokens_without) * 100 if T.tokens_without else 0
    lines.append(f"{'total':<10}{'':>8}{T.calls:>6}{'':>10}{T.tokens_actual:>13,}{T.tokens_without:>13,}"
                 f"{T.usd_actual:>8.2f}{T.usd_without:>10.2f}{T.usd_map:>7.3f}{T.usd_compact:>10.3f}{T.usd_saved:>9.2f}")
    lines += [""] + cost_breakdown(rows) + [
              "", f"Input tokens sent: {pct:.0f}% fewer with the map. "
              f"Auto-compactions avoided: {T.compactions_avoided}. Cold-cache calls: {T.cold_calls}.",
              "$ compact = Claude Code's own summarising call at each compact, estimated (history read "
              "once + summary written); the transcript does not record it.",
              f"Assumes the same work either way, auto-compact where your agent's own settings put it "
              f"({_points(rows)}; ctxmage's own setting excluded), and no long-context surcharge (see savings.py)."]
    return "\n".join(lines)

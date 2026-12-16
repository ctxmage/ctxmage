"""Anonymous usage reports: what TELEMETRY.md promises, in the shape telemetry/schema.json allows.

Flow, all from the Stop hook (which runs in the background) and never blocking a session:
- every turn: note that this project and session were active today (local only);
- once a day per project: turn each finished restore into a `restore` event and queue it;
- once a day per install: send the queue plus a `checkin` for each finished day, in one POST with
  a 2-second limit. A failed send is dropped, never retried.

Nothing is sent until the notice has been shown once (or a week after first use), never from CI,
and never when it is turned off (`ctxmage telemetry off`, CTXMAGE_TELEMETRY=0, DO_NOT_TRACK=1).
Nothing is sent either while no endpoint is configured (CTXMAGE_TELEMETRY_URL or ENDPOINT below).

State lives in ~/.config/ctxmage/ (CTXMAGE_CONFIG_DIR moves it), outside every project folder, so
a committed project can't carry an install's ID or keys.
"""
from __future__ import annotations

import calendar
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import uuid
from collections import Counter
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from . import __version__

ENDPOINT = "https://api.brainstorm-map.com/functions/v1/ctxmage-telemetry"  # CTXMAGE_TELEMETRY_URL overrides it
SCHEMA = 1
TIMEOUT_S = 2.0
MAX_EVENTS = 200       # the schema's limit for one report
NOTICE_GRACE_S = 7 * 86400
CI_VARS = ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "BUILDKITE", "CIRCLECI", "TF_BUILD", "JENKINS_URL", "TEAMCITY_VERSION")
PROJECT_STATE = "telemetry.json"   # in <project>/.ctxmage/: which restores were queued

NOTICE = ("Basic daily reports help identify which setups save tokens. They include a random install ID, "
          "setup categories, model usage and savings estimates. They exclude code, prompts, file names "
          "and map contents. Preview with `ctxmage telemetry show` or disable with `ctxmage telemetry off`.")


# ---- local state -----------------------------------------------------------

def state_dir() -> Path:
    return Path(os.environ.get("CTXMAGE_CONFIG_DIR") or Path.home() / ".config" / "ctxmage")


def _read(name: str, default):
    try:
        return json.loads((state_dir() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write(name: str, obj) -> None:
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".{name}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(obj, indent=1), encoding="utf-8")
    os.replace(tmp, d / name)


@contextmanager
def _locked():
    from .store import _lock_file, _unlock_file
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    with open(d / ".telemetry.lock", "a+b") as fh:
        _lock_file(fh)
        try:
            yield
        finally:
            _unlock_file(fh)


def load_state() -> dict:
    s = _read("telemetry.json", {})
    if not s.get("install_id"):
        s.update(install_id=str(uuid.uuid4()), first_seen=time.time())
    s.setdefault("enabled", True)
    s.setdefault("level", "basic")
    s.setdefault("sent_days", [])
    s.setdefault("project_keys", {})
    s.setdefault("session_keys", {})
    return s


def save_state(s: dict) -> None:
    keys = s.get("session_keys", {})
    if len(keys) > 500:   # keep the newest; old sessions never report again
        s["session_keys"] = dict(list(keys.items())[-500:])
    s["sent_days"] = sorted(s.get("sent_days", []))[-60:]
    _write("telemetry.json", s)


def endpoint() -> str:
    return os.environ.get("CTXMAGE_TELEMETRY_URL", ENDPOINT).rstrip("/")


def off_reason(state: dict | None = None, env=None) -> str:
    """Why nothing may be sent or collected right now ("" when reports are on)."""
    env = os.environ if env is None else env
    if str(env.get("DO_NOT_TRACK", "")).lower() not in ("", "0", "false"):
        return "DO_NOT_TRACK is set"
    if str(env.get("CTXMAGE_TELEMETRY", "")).lower() in ("0", "false", "off", "no"):
        return "CTXMAGE_TELEMETRY is off"
    if any(env.get(v) for v in CI_VARS):
        return "running in CI"
    if state is not None and not state.get("enabled", True):
        return "turned off with `ctxmage telemetry off`"
    return ""


def notice_due(state: dict) -> bool:
    return not state.get("notice_shown")


def mark_notice_shown(state: dict | None = None) -> None:
    with _locked():
        s = state or load_state()
        s["notice_shown"] = s.get("notice_shown") or time.time()
        save_state(s)


def take_notice() -> str:
    """The notice once, for a user-facing output (stats, savings, a hint); "" after that or when off."""
    try:
        s = load_state()
        if off_reason(s) or not notice_due(s):
            return ""
        mark_notice_shown(s)
        return NOTICE
    except Exception:
        return ""


def may_send(state: dict, now: float | None = None) -> bool:
    now = now or time.time()
    return bool(state.get("notice_shown")) or now - state.get("first_seen", now) > NOTICE_GRACE_S


# ---- small descriptors -------------------------------------------------------

def day_of(t: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(t))


def size_band(n: int) -> str:
    for limit, band in ((0, "0"), (9, "1-9"), (99, "10-99"), (999, "100-999"), (9999, "1k-10k")):
        if n <= limit:
            return band
    return "10k+"


def tokens_band(n: int) -> str:
    for limit, band in ((20_000, "<20k"), (60_000, "20-60k"), (120_000, "60-120k"), (250_000, "120-250k"),
                        (500_000, "250-500k"), (1_000_000, "500k-1M")):
        if n < limit:
            return band
    return "1M+"


def share_band(f: float) -> str:
    for limit, band in ((0.10, "0-10%"), (0.25, "10-25%"), (0.50, "25-50%"), (0.75, "50-75%")):
        if f < limit:
            return band
    return "75-100%"


def os_family() -> str:
    return {"darwin": "macos", "win32": "windows", "cygwin": "windows"}.get(sys.platform,
            "linux" if sys.platform.startswith("linux") else "other")


def model_family(model: str) -> str:
    m = (model or "").lower().split(":")[-1]
    if not m:
        return "unknown"
    return next((f for f in ("fable", "opus", "sonnet", "haiku", "gemini") if f in m),
                "gpt" if ("gpt" in m or re.match(r"^o\d", m)) else "other")


# Keep this public vocabulary in sync with the schema. Never send custom deployment names.
PUBLIC_MODELS = {
    "claude-fable-5-2",
    "claude-fable-5-1",
    "claude-fable-5",
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-opus-4-8",
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-sonnet-5-5",
    "claude-sonnet-5",
    "claude-sonnet-4-6",
    "claude-haiku-5-5",
    "gpt-6.3-astra",
    "gpt-6.2-astra",
    "gpt-6.2-sol",
    "gpt-6.1-sol",
    "gpt-6.1-terra",
    "gpt-6-astra",
    "gpt-6-sol",
    "gpt-6-luna",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-5.5",
    "gpt-5.4",
    "gpt-5.3-codex",
    "gpt-5-mini",
    "gpt-5",
    "gemini-3.5-flash-lite",
}


def model_breakdown(usage: dict) -> tuple[str, list[dict]]:
    from .pricing import _bedrock_base_id

    groups = {}
    families = set()
    for raw, counts in usage.items():
        name = _bedrock_base_id(raw.split(":")[-1].lower())
        family = model_family(name)
        families.add(family)
        label = name if name in PUBLIC_MODELS else family
        group = groups.setdefault(label, {"model": label})
        for key, value in counts.items():
            group[key] = group.get(key, 0) + value
    for group in groups.values():
        for key in ("usd_with", "usd_without"):
            group[key] = round(group[key], 8)
    family = "mixed" if len(families) > 1 else next(iter(families), "unknown")
    return family, list(groups.values())


def setup(cfg, agent: str, family: str = "unknown") -> dict:
    from . import billing
    from .backends import backend_for
    from .builders import builder_for
    try:
        builder = "heuristic" if builder_for(cfg)[0].name == "heuristic" else "llm"
    except Exception:
        builder = "heuristic"
    try:
        backend = backend_for(cfg).name
    except Exception:
        backend = "local"
    return {"version": __version__, "agent": agent if agent in ("claude", "codex") else "claude",
            "builder": builder, "backend": backend if backend in ("local", "graphctx") else "other",
            "plan": billing.detect(cfg.plan, agent).kind, "model_family": family}


def _key(state: dict, table: str, name: str) -> str:
    keys = state.setdefault(table, {})
    if name not in keys:
        keys[name] = str(uuid.uuid4())
    return keys[name]


def _epoch(ts: str) -> float | None:
    """Seconds since the epoch for a transcript timestamp, which is UTC."""
    try:
        # timegm reads the struct as UTC. mktime would read it as local time and shift it by an
        # hour while daylight saving is in effect.
        return float(calendar.timegm(time.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S")))
    except (ValueError, TypeError):
        return None


# ---- activity, restores, project traits ---------------------------------------

def record_activity(store, session_id: str, agent: str, now: float | None = None) -> None:
    """Cheap, every turn: which projects and sessions were used today. Never leaves the machine
    as such; only counts do."""
    now = now or time.time()
    act = _read("telemetry-activity.json", {})
    day = act.setdefault(day_of(now), {"projects": [], "sessions": [], "agent": agent})
    if str(store.project) not in day["projects"]:
        day["projects"].append(str(store.project))
    if session_id and session_id not in day["sessions"]:
        day["sessions"].append(session_id)
    day["agent"] = agent or day.get("agent", "claude")
    for old in sorted(act)[:-30]:
        del act[old]
    _write("telemetry-activity.json", act)


def restore_events(store, cfg, state: dict, now: float | None = None, commit: bool = True) -> list[dict]:
    """Finished restores of this project not queued yet, as `restore` events. A restore is finished
    once a later one exists in its session, or its transcript has been quiet for a day."""
    from . import engine, savings
    now = now or time.time()
    ledger = store.read_jsonl("ledger.jsonl")
    rehydrates = [r for r in ledger if r.get("kind") == "rehydrate"]
    recalls = sorted(r.get("at", 0) for r in ledger if r.get("kind") == "recall")
    recall_rows = sorted((r for r in ledger if r.get("kind") == "recall"), key=lambda r: r.get("at", 0))
    pstate = store.read_json(PROJECT_STATE, {}) or {}
    done = set(pstate.get("queued", []))
    rows = savings.project_savings(store, cfg)
    cmap = store.load_map()
    detailed = state.get("level") == "detailed"
    events, newly = [], []
    for i, (row, rh) in enumerate(zip(rows, rehydrates)):
        at = rh.get("at", 0)
        ident = f"{at:.6f}"
        if ident in done:
            continue
        if row.note == "transcript not found":
            newly.append(ident)
            continue
        later = [r for r in rehydrates[i + 1:] if r.get("session") == rh.get("session")]
        path = Path(rh.get("transcript_path") or "")
        quiet = not path.exists() or now - path.stat().st_mtime > 86400
        if not row.calls or not (later or quiet):
            continue
        end = min([r.get("at", now) for r in rehydrates[i + 1:]] or [now])
        window = [t for t in recalls if at <= t < end]
        tenth = next((_epoch(c.get("t", "")) for c in row.per_call[9:10]), None) or end
        agent = engine.agent_of(rh.get("transcript_path"))
        family, usage = model_breakdown(row.model_usage)
        su = setup(cfg, agent, family)
        if rh.get("backend"):   # the backend that made this restore, not today's
            su["backend"] = rh["backend"] if rh["backend"] in ("local", "graphctx") else "other"
        ev = {"type": "restore", "id": str(uuid.uuid4()), "day": day_of(at), "setup": su,
              "mode": row.mode, "nth_in_session": 1 + sum(1 for r in rehydrates[:i] if r.get("session") == rh.get("session")),
              "context_dropped": tokens_band(row.dropped_tokens), "restored_tokens": int(row.restored_tokens),
              "map_nodes": size_band(int(rh.get("map_nodes", 0))), "calls_after": row.calls,
              "model_usage": usage,
              "cold_calls": row.cold_calls, "compactions_avoided": row.compactions_avoided,
              "tokens_with": row.tokens_actual, "tokens_without": row.tokens_without,
              "usd_with": round(row.usd_actual + row.usd_map + row.usd_compact, 4),
              "usd_without": round(row.usd_without, 4), "usd_map": round(row.usd_map, 4),
              "usd_compact": round(row.usd_compact, 4), "recalls_after": len(window),
              "recalls_first_10_calls": sum(1 for t in window if t <= tenth)}
        if detailed:
            ev["detail"] = _restore_detail(state, store, cmap, rh, [r for r in recall_rows if at <= r.get("at", 0) < end], now)
        events.append(ev)
        newly.append(ident)
    if commit and newly:
        pstate["queued"] = sorted(done | set(newly))[-2000:]
        store.write_json(PROJECT_STATE, pstate)
    return events


def _restore_detail(state, store, cmap, rh, recall_rows, now) -> dict:
    picked = [cmap.nodes[n] for n in rh.get("node_ids", []) if n in cmap.nodes]
    kinds = Counter(n.kind if n.kind in ("goal", "topic", "task", "decision", "finding", "question", "file") else "other"
                    for n in picked)
    at = rh.get("at", now)

    def age(n):
        if n.session == rh.get("session"):
            return "this_session"
        d = (at - (n.created_at or at)) / 86400
        return "under_1d" if d < 1 else "1_7d" if d < 7 else "over_7d"
    retried = sum(1 for a, b in zip(recall_rows, recall_rows[1:])
                  if b.get("at", 0) - a.get("at", 0) < 180 and b.get("query") != a.get("query"))
    d = {"session_key": _key(state, "session_keys", rh.get("session", "")),
         "project_key": _key(state, "project_keys", str(store.project)),
         "map_nodes": int(rh.get("map_nodes", len(cmap.nodes))), "map_links": len(cmap.edges),
         "recalls_empty": sum(1 for r in recall_rows if not r.get("passages") and not r.get("nodes")),
         "recalls_retried": retried}
    if picked:
        d["picked_by_kind"] = dict(kinds)
        d["picked_by_age"] = dict(Counter(age(n) for n in picked))
    from .builders.heuristic import RULE_PREFIX
    rules = [n for n in cmap.nodes.values() if n.topic.startswith(RULE_PREFIX) and (n.created_at or 0) <= at]
    if rules:
        d["standing_rules_seen"] = len(rules)
        d["standing_rules_carried"] = sum(1 for n in picked if n.topic.startswith(RULE_PREFIX))
    return d


LANG = {".py": "python", ".ts": "typescript", ".tsx": "typescript", ".js": "javascript", ".jsx": "javascript",
        ".mjs": "javascript", ".go": "go", ".rs": "rust", ".java": "java", ".kt": "kotlin", ".swift": "swift",
        ".cs": "csharp", ".cpp": "cpp", ".cc": "cpp", ".hpp": "cpp", ".c": "c", ".h": "c", ".rb": "ruby",
        ".php": "php", ".sh": "shell", ".html": "markup", ".css": "markup", ".md": "markup"}


def project_traits(project: Path) -> dict:
    """Rough size and main languages of a git project, from `git ls-files` (counts only)."""
    try:
        out = subprocess.run(["git", "-C", str(project), "ls-files"], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return {}
    if out.returncode != 0:
        return {}
    files = [f for f in out.stdout.splitlines() if f]
    if not files:
        return {"repo_files": "0"}
    langs = Counter(LANG.get(PurePosixPath(f).suffix.lower(), "other") for f in files)
    top = {k: share_band(v / len(files)) for k, v in langs.most_common(3)}
    return {"repo_files": size_band(len(files)), "languages": top}


def _counts_for(project: str, day: str) -> tuple[int, int]:
    """Restores and recalls in one project on one day, from its ledger."""
    from .store import Store
    try:
        ledger = Store(project).read_jsonl("ledger.jsonl")
    except Exception:
        return 0, 0
    on = [r for r in ledger if day_of(r.get("at", 0)) == day]
    return sum(r.get("kind") == "rehydrate" for r in on), sum(r.get("kind") == "recall" for r in on)


def daily_events(state: dict, cfg, now: float | None = None) -> tuple[list[dict], list[str]]:
    """`checkin` (and, at the detailed level, `project`) events for finished days not sent yet."""
    from .store import Store
    now = now or time.time()
    today = day_of(now)
    act = _read("telemetry-activity.json", {})
    detailed = state.get("level") == "detailed"
    events, days = [], []
    for day in sorted(act):
        if day >= today or day in state.get("sent_days", []):
            continue
        a = act[day]
        counts = [_counts_for(p, day) for p in a["projects"]]
        ev = {"type": "checkin", "day": day, "setup": setup(cfg, a.get("agent", "claude")),
              "os": os_family(), "sessions": len(a["sessions"]),
              "restores": sum(c[0] for c in counts), "recalls": sum(c[1] for c in counts),
              "projects": size_band(len(a["projects"]))}
        if detailed:
            ev["detail"] = {"project_keys": [_key(state, "project_keys", p) for p in a["projects"]][:100]}
            for p, (restores, recalls) in zip(a["projects"], counts):
                try:
                    cmap = Store(p).load_map()
                except Exception:
                    continue
                first = min((n.created_at for n in cmap.nodes.values() if n.created_at), default=now)
                pev = {"type": "project", "day": day, "project_key": _key(state, "project_keys", p),
                       "map_nodes": len(cmap.nodes), "map_links": len(cmap.edges),
                       "map_age_days": max(0, int((now - first) // 86400)),
                       "restores": restores, "recalls": recalls, **project_traits(Path(p))}
                events.append(pev)
        events.append(ev)
        days.append(day)
    return events, days


# ---- the report --------------------------------------------------------------

def report(state: dict, events: list[dict]) -> dict | None:
    if not events:
        return None
    return {"schema": SCHEMA, "level": state.get("level", "basic"), "install_id": state["install_id"],
            "events": events[:MAX_EVENTS]}


def post(url: str, body: dict, timeout: float = TIMEOUT_S) -> bool:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"content-type": "application/json",
                                          "user-agent": f"ctxmage/{__version__}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def tick(store, cfg, session_id: str, transcript_path: str, now: float | None = None) -> str:
    """Called by the Stop hook. Returns what happened, for hook.log."""
    from . import engine
    now = now or time.time()
    with _locked():
        state = load_state()
        if off_reason(state):
            return "off"
        record_activity(store, session_id, engine.agent_of(transcript_path), now)
        pstate = store.read_json(PROJECT_STATE, {}) or {}
        queue = _read("telemetry-queue.json", [])
        if pstate.get("collected") != day_of(now):
            queue += restore_events(store, cfg, state, now)
            pstate = store.read_json(PROJECT_STATE, {}) or {}
            pstate["collected"] = day_of(now)
            store.write_json(PROJECT_STATE, pstate)
            queue = queue[-MAX_EVENTS:]
        result = "queued"
        if endpoint() and state.get("last_send") != day_of(now) and may_send(state, now):
            ok, n, days = _send(state, cfg, queue, now)
            if n:
                result = "sent" if ok else "send failed (dropped)"
                queue = []                     # sent or dropped: never retried
                state["sent_days"] = state.get("sent_days", []) + days
            state["last_send"] = day_of(now)
        _write("telemetry-queue.json", queue)
        save_state(state)
        return result


def _send(state: dict, cfg, queue: list[dict], now: float) -> tuple[bool, int, list[str]]:
    """Post the finished days plus `queue` as one report: (sent?, events in it, days it covered).
    A sent report is logged to telemetry-sent.jsonl."""
    daily, days = daily_events(state, cfg, now)
    body = report(state, daily + queue)
    if not body:
        return False, 0, []
    started = time.monotonic()
    ok = post(endpoint(), body)
    if ok:
        with open(state_dir() / "telemetry-sent.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": now, "report": body}) + "\n")
        if (state_dir() / "leaderboard.json").is_file():
            from . import leaderboard
            try:
                leaderboard.after_report(body, TIMEOUT_S - (time.monotonic() - started))
            except (OSError, ValueError, KeyError, AttributeError, TypeError):
                pass  # a separate publication failure must never duplicate a sent report
    return ok, len(body["events"]), days


def send_now(store, cfg, now: float | None = None) -> str:
    """`ctxmage telemetry send`: collect finished restores from this project and every project
    used in the last 30 days, then send them with the finished days right away, whatever the
    daily schedule says. Asking for it counts as having seen the notice. A failed send keeps the
    queue for the next try (the automatic daily send drops it instead)."""
    from .engine import open_store
    now = now or time.time()
    with _locked():
        state = load_state()
        why = off_reason(state)
        if why:
            return f"usage reports are off ({why}); nothing was sent"
        if not endpoint():
            return "no endpoint is set, so nothing was sent"
        state["notice_shown"] = state.get("notice_shown") or now
        queue = _read("telemetry-queue.json", [])
        projects = {str(store.project): (store, cfg)}
        for day in _read("telemetry-activity.json", {}).values():
            for p in day.get("projects", []):
                if p not in projects and Path(p).is_dir():
                    try:
                        projects[p] = open_store(p)
                    except Exception:
                        continue
        for st, c in projects.values():
            try:
                queue += restore_events(st, c, state, now)
            except Exception:
                continue
        queue = queue[-MAX_EVENTS:]
        ok, n, days = _send(state, cfg, queue, now)
        if not n:
            msg = "nothing to send yet: reports hold finished days and finished restores"
        elif ok:
            queue = []
            state["last_send"] = day_of(now)
            state["sent_days"] = state.get("sent_days", []) + days
            msg = f"sent a report with {n} event{'s' if n != 1 else ''} (see `{state_dir() / 'telemetry-sent.jsonl'}`)"
        else:
            msg = "the server could not be reached or did not accept the report; it is kept and goes out with the next send"
        _write("telemetry-queue.json", queue)
        save_state(state)
        return msg


def preview(store, cfg, now: float | None = None) -> dict | None:
    """The next report as it stands, without changing anything (for `ctxmage telemetry show`)."""
    now = now or time.time()
    state = load_state()
    queued = _read("telemetry-queue.json", [])
    pending = restore_events(store, cfg, state, now, commit=False)
    daily, _ = daily_events(state, cfg, now)
    return report(state, daily + queued + pending)


def _new_id(state: dict) -> None:
    """A fresh install ID and fresh keys, so later reports can't be linked to earlier ones."""
    state.update(install_id=str(uuid.uuid4()), project_keys={}, session_keys={})


def reset_id() -> str:
    with _locked():
        state = load_state()
        _new_id(state)
        save_state(state)
    return "made a new install ID; later reports can't be linked to earlier ones"


def forget() -> str:
    """Ask the server to delete everything sent under this install ID, then make a new one."""
    with _locked():
        state = load_state()
        url = endpoint()
        msg = "nothing had been sent"
        if url and state.get("last_send"):
            ok = post(url + "/forget", {"install_id": state["install_id"]}, timeout=10)
            if not ok:
                return "could not reach the server; nothing was changed, try again later"
            msg = "the server deleted this install's reports"
            if url == ENDPOINT and _read("leaderboard.json", {}).get("installation") == state["install_id"]:
                (state_dir() / "leaderboard.json").unlink(missing_ok=True)
        _new_id(state)
        save_state(state)
        _write("telemetry-queue.json", [])
        return msg + "; a new install ID was made"

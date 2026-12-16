"""Anonymous usage reports: what TELEMETRY.md promises, in the shape telemetry/schema.json allows.

Flow, never blocking a session:
- every turn (Stop hook): note that this project and session were active today (local only), and
  at most once an hour start a detached background process (`python -m ctxmage.telemetry_send`).
  The hook never waits for it, for collection or for the network;
- that process collects what changed since the last report: check-ins (today's so far, replaced
  on the server as the day goes on), and restores from every project used in the last 30 days,
  including restores still being measured. Each restore has an id derived from the install ID and
  the restore, so a resend updates the server's row instead of adding one;
- it posts them in one request with a 2-second limit. Only what the server accepted is marked as
  sent; the rest goes again with the next report.

Nothing is sent until the notice has been shown once (or a week after first use), never from CI,
and never when it is turned off (`ctxmage telemetry off`, CTXMAGE_TELEMETRY=0, DO_NOT_TRACK=1).
Nothing is sent either while no endpoint is configured (CTXMAGE_TELEMETRY_URL or ENDPOINT below).

State lives in ~/.config/ctxmage/ (CTXMAGE_CONFIG_DIR moves it), outside every project folder, so
a committed project can't carry an install's ID or keys.
"""
from __future__ import annotations

import calendar
import hashlib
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
SEND_EVERY_S = 3600    # at most one report an hour
CI_VARS = ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "BUILDKITE", "CIRCLECI", "TF_BUILD", "JENKINS_URL", "TEAMCITY_VERSION")
PROJECT_STATE = "telemetry.json"   # in <project>/.ctxmage/: what was sent for each restore

NOTICE = ("Basic usage reports help identify which setups save tokens. They include a random install ID, "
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


def _try_lock(fh) -> bool:
    try:
        import fcntl
    except ImportError:
        import msvcrt
        fh.seek(0)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


@contextmanager
def _locked(wait: bool = True, name: str = ".telemetry.lock"):
    """Yields True with the lock held. With wait=False it yields False at once when another
    process holds it, so a caller in a session's path never waits for a background send."""
    from .store import _lock_file, _unlock_file
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    with open(d / name, "a+b") as fh:
        if wait:
            _lock_file(fh)
            held = True
        else:
            held = _try_lock(fh)
        try:
            yield held
        finally:
            if held:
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


def mark_notice_shown(state: dict | None = None, wait: bool = True) -> None:
    with _locked(wait) as held:
        if not held:
            return      # a send is running; the notice is marked next time instead
        s = state or load_state()
        s["notice_shown"] = s.get("notice_shown") or time.time()
        save_state(s)


def take_notice() -> str:
    """The notice once, for a user-facing output (stats, savings, a hint); "" after that or when off."""
    try:
        s = load_state()
        if off_reason(s) or not notice_due(s):
            return ""
        mark_notice_shown(s, wait=False)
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
    with _locked(name=".activity.lock"):   # held for a read and a write, never across a send
        _record(store, session_id, agent, now)


def _record(store, session_id: str, agent: str, now: float) -> None:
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


def restore_id(state: dict, project, ident: str) -> str:
    """The same id every time this restore is reported by this install, shaped as a version-4 UUID.
    Nothing in it can be read back: it is a hash of the install ID, the project and the restore."""
    h = hashlib.sha256(f"{state['install_id']}|{project}|{ident}".encode("utf-8")).digest()
    return str(uuid.UUID(bytes=h[:16], version=4))


def _sent_record(pstate: dict) -> tuple[dict, set]:
    """What this project already reported: {restore: [calls_after, final]}, plus restores that
    versions before 0.3.4 reported once finished (under a random id) and that are never resent."""
    return pstate.get("sent", {}), set(pstate.get("queued", []))


def restore_events(store, cfg, state: dict, now: float | None = None) -> list[tuple[dict, tuple]]:
    """[(restore event, (ident, calls_after, final))] for this project's restores that changed since
    they were last reported. A restore is reported while it is still being measured and again as
    calls add to it; it is final once a later one exists in its session, or its transcript has
    been quiet for a day. Nothing is marked as sent here: `_mark_sent` does that after a send."""
    from . import engine, savings
    now = now or time.time()
    ledger = store.read_jsonl("ledger.jsonl")
    rehydrates = [r for r in ledger if r.get("kind") == "rehydrate"]
    if not rehydrates:
        return []
    recalls = sorted(r.get("at", 0) for r in ledger if r.get("kind") == "recall")
    recall_rows = sorted((r for r in ledger if r.get("kind") == "recall"), key=lambda r: r.get("at", 0))
    pstate = store.read_json(PROJECT_STATE, {}) or {}
    sent, legacy = _sent_record(pstate)
    rows = savings.project_savings(store, cfg)
    cmap = store.load_map()
    detailed = state.get("level") == "detailed"
    out, missing = [], []
    for i, (row, rh) in enumerate(zip(rows, rehydrates)):
        at = rh.get("at", 0)
        ident = f"{at:.6f}"
        if ident in legacy or (sent.get(ident) or [0, False])[1]:
            continue
        if row.note == "transcript not found":
            missing.append(ident)
            continue
        if not row.calls:
            continue
        later = [r for r in rehydrates[i + 1:] if r.get("session") == rh.get("session")]
        path = Path(rh.get("transcript_path") or "")
        quiet = not path.exists() or now - path.stat().st_mtime > 86400
        final = bool(later or quiet)
        if sent.get(ident) == [row.calls, final]:
            continue                                   # nothing new since the last report
        end = min([r.get("at", now) for r in rehydrates[i + 1:]] or [now])
        window = [t for t in recalls if at <= t < end]
        tenth = next((_epoch(c.get("t", "")) for c in row.per_call[9:10]), None) or end
        agent = engine.agent_of(rh.get("transcript_path"))
        family, usage = model_breakdown(row.model_usage)
        su = setup(cfg, agent, family)
        if rh.get("backend"):   # the backend that made this restore, not today's
            su["backend"] = rh["backend"] if rh["backend"] in ("local", "graphctx") else "other"
        ev = {"type": "restore", "id": restore_id(state, store.project, ident), "final": final,
              "day": day_of(at), "setup": su,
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
        out.append((ev, (ident, row.calls, final)))
    if missing:   # nothing to measure, ever: settle them locally, nothing is sent
        _mark_sent(store, [(m, 0, True) for m in missing])
    return out


def _mark_sent(store, marks: list[tuple]) -> None:
    if not marks:
        return
    pstate = store.read_json(PROJECT_STATE, {}) or {}
    sent = pstate.setdefault("sent", {})
    for ident, calls, final in marks:
        sent[ident] = [calls, final]
    pstate["sent"] = dict(sorted(sent.items())[-2000:])
    store.write_json(PROJECT_STATE, pstate)


def _project_sig(store, now: float) -> list:
    """Cheap fingerprint of what a project's restores could report: the ledger's size and time,
    and for each restore not yet final, its transcript's time and whether it has been quiet a
    day. Unchanged since the last report means the costly savings pass can be skipped."""
    led = store.dir / "ledger.jsonl"
    try:
        st = led.stat()
    except OSError:
        return []
    sig = [st.st_size, int(st.st_mtime)]
    pstate = store.read_json(PROJECT_STATE, {}) or {}
    sent, legacy = _sent_record(pstate)
    for r in store.read_jsonl("ledger.jsonl"):
        if r.get("kind") != "rehydrate":
            continue
        ident = f"{r.get('at', 0):.6f}"
        if ident in legacy or (sent.get(ident) or [0, False])[1]:
            continue
        path = Path(r.get("transcript_path") or "")
        mt = path.stat().st_mtime if path.exists() else 0
        sig.append([ident, int(mt), now - mt > 86400])
    return sig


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


def daily_events(state: dict, cfg, now: float | None = None) -> tuple[list[dict], list]:
    """`checkin` (and, at the detailed level, `project`) events for finished days not sent yet,
    and for today so far when it changed since the last report (the server replaces a day's
    check-in on each resend). Returns (events, today's fingerprint)."""
    from .store import Store
    now = now or time.time()
    today = day_of(now)
    act = _read("telemetry-activity.json", {})
    detailed = state.get("level") == "detailed"
    events, today_sig = [], None
    for day in sorted(act):
        if day > today or day in state.get("sent_days", []):
            continue
        a = act[day]
        counts = [_counts_for(p, day) for p in a["projects"]]
        if day == today:
            today_sig = [len(a["sessions"]), len(a["projects"]), sum(c[0] for c in counts),
                         sum(c[1] for c in counts), a.get("agent", "claude")]
            if state.get("today_sent") == {"day": today, "sig": today_sig}:
                continue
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
    return events, today_sig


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


def _projects(store, cfg) -> dict:
    """This project and every project used in the last 30 days (the activity log)."""
    from .engine import open_store
    projects = {str(store.project): (store, cfg)}
    for day in _read("telemetry-activity.json", {}).values():
        for p in day.get("projects", []):
            if p not in projects and Path(p).is_dir():
                try:
                    projects[p] = open_store(p)
                except Exception:
                    continue
    return projects


def collect_restores(store, cfg, state: dict, now: float | None = None,
                     use_sigs: bool = True) -> tuple[list[dict], list[tuple], dict]:
    """Restores that changed since the last report, from every recent project, wherever this
    runs: (events, [(store, mark)] in the same order, {project: fingerprint}). With use_sigs,
    projects whose fingerprint matches the last report are skipped without the savings pass."""
    now = now or time.time()
    known = state.get("project_sigs", {}) if use_sigs else {}
    events, marks, sigs = [], [], {}
    for name, (st, c) in _projects(store, cfg).items():
        try:
            sig = _project_sig(st, now)
            sigs[name] = sig
            if use_sigs and known.get(name) == sig:
                continue
            for ev, mark in restore_events(st, c, state, now):
                events.append(ev)
                marks.append((st, mark))
        except Exception:
            continue    # one unreadable project must not hold back the others
    return events, marks, sigs


def _deliver(state: dict, store, cfg, now: float) -> tuple[bool | None, int]:
    """Collect everything new, post it, and mark as sent only what the server accepted:
    (None when there was nothing new, else whether the send worked; events sent)."""
    legacy = _read("telemetry-queue.json", [])     # queued by versions before 0.3.4
    daily, today_sig = daily_events(state, cfg, now)
    restores, marks, sigs = collect_restores(store, cfg, state, now)
    body = report(state, legacy + daily + restores)
    if not body:
        state["project_sigs"] = sigs
        return None, 0
    ok = post(endpoint(), body)
    if not ok:
        return False, len(body["events"])
    with open(state_dir() / "telemetry-sent.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": now, "report": body}) + "\n")
    went = {id(e) for e in body["events"]}
    today = day_of(now)
    state["sent_days"] = state.get("sent_days", []) + [
        e["day"] for e in daily if id(e) in went and e["type"] == "checkin" and e["day"] < today]
    if any(id(e) in went and e["type"] == "checkin" and e["day"] == today for e in daily):
        state["today_sent"] = {"day": today, "sig": today_sig}
    by_store: dict = {}
    for ev, (st, mark) in zip(restores, marks):
        if id(ev) in went:
            by_store.setdefault(id(st), (st, []))[1].append(mark)
    for st, ms in by_store.values():
        _mark_sent(st, ms)
    if all(id(e) in went for e in restores):
        state["project_sigs"] = sigs
    _write("telemetry-queue.json", [e for e in legacy if id(e) not in went])
    state["last_send"] = today
    state["last_send_at"] = now
    return True, len(body["events"])


def _due(state: dict, now: float) -> bool:
    return bool(endpoint()) and may_send(state, now) and now - state.get("last_try_at", 0) >= SEND_EVERY_S


def _spawn(project) -> None:
    """Start `python -m ctxmage.telemetry_send <project>` fully detached: its own session or
    process group, no pipes shared with the hook, never waited for."""
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
          "close_fds": True}
    if os.name == "nt":
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        kw["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000
    else:
        kw["start_new_session"] = True
    subprocess.Popen([sys.executable, "-m", "ctxmage.telemetry_send", str(project)], **kw)


def tick(store, cfg, session_id: str, transcript_path: str, now: float | None = None) -> str:
    """Called by the Stop hook on every turn. Records today's activity (one small local file,
    under its own lock) and, at most once an hour, starts a detached process that collects and
    sends the report. It never waits for that process, for the send lock or for the network."""
    from . import engine
    now = now or time.time()
    if not (state_dir() / "telemetry.json").exists():
        with _locked(wait=False) as held:      # first use: fix the install ID and first_seen
            if held:
                save_state(load_state())
    state = load_state()                       # a read; a send in progress replaces it atomically
    if off_reason(state):
        return "off"
    record_activity(store, session_id, engine.agent_of(transcript_path), now)
    if not _due(state, now):
        return "queued"
    _spawn(store.project)
    return "started a send"


def send_due(project: str, now: float | None = None) -> str:
    """The detached process `tick` starts. Exits at once if another send holds the lock."""
    from .engine import open_store
    now = now or time.time()
    with _locked(wait=False) as held:
        if not held:
            return "another send is running"
        state = load_state()
        if off_reason(state) or not _due(state, now):
            return "not due"
        state["last_try_at"] = now
        save_state(state)                      # a failure waits an hour too, never a retry storm
        store, cfg = open_store(project)
        ok, n = _deliver(state, store, cfg, now)
        save_state(state)
    result = "nothing new" if ok is None else ("sent" if ok else "send failed (kept for the next report)")
    if ok is not None:
        try:
            store.append_jsonl("hook.log", {"at": time.time(), "event": "telemetry", "result": result, "events": n})
        except OSError:
            pass
    return result


def send_now(store, cfg, now: float | None = None) -> str:
    """`ctxmage telemetry send`: collect what changed, from this project and every project used in
    the last 30 days, and send it right away, whatever the hourly schedule says. Asking for it
    counts as having seen the notice. A failed send is kept for the next report."""
    now = now or time.time()
    with _locked():
        state = load_state()
        why = off_reason(state)
        if why:
            return f"usage reports are off ({why}); nothing was sent"
        if not endpoint():
            return "no endpoint is set, so nothing was sent"
        state["notice_shown"] = state.get("notice_shown") or now
        ok, n = _deliver(state, store, cfg, now)
        save_state(state)
    if ok is None:
        return "nothing to send: everything has been reported"
    if ok:
        return f"sent a report with {n} event{'s' if n != 1 else ''} (see `{state_dir() / 'telemetry-sent.jsonl'}`)"
    return "the server could not be reached or did not accept the report; it is kept and goes out with the next send"


def preview(store, cfg, now: float | None = None) -> dict | None:
    """The next report as it stands, without changing anything (for `ctxmage telemetry show`)."""
    now = now or time.time()
    state = load_state()
    legacy = _read("telemetry-queue.json", [])
    daily, _ = daily_events(state, cfg, now)
    restores, _, _ = collect_restores(store, cfg, state, now, use_sigs=False)
    return report(state, legacy + daily + restores)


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
        _new_id(state)
        save_state(state)
        _write("telemetry-queue.json", [])
        return msg + "; a new install ID was made"

"""ctxmage CLI (also what the slash commands call)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import billing, engine, savings
from .store import ROOT_ID
from .transcript import read_new


def _session(store, args):
    last = store.read_json("last_session.json", {}) or {}
    sid = args.session or last.get("session_id")
    path = args.transcript or last.get("transcript_path")
    if not sid or not path:
        sys.exit("ctxmage: no session recorded yet for this project (send one prompt first)")
    return sid, path


def cmd_show(store, cfg, args):
    cmap = store.load_map()
    if len(cmap.nodes) <= 1:
        print("ctxmage: the map is empty so far.")
        return
    print(cmap.outline(args.max, include_files=args.files))
    print(f"\n({len(cmap.nodes)} nodes, {len(cmap.edges)} links)")


def cmd_focus(store, cfg, args):
    cmap = store.load_map()
    if not args.topic:
        store.p("focus.json").unlink(missing_ok=True)
        print("ctxmage: focus cleared.")
        return
    fid = engine.resolve_focus(cmap, args.topic)
    if not fid:
        sys.exit(f"ctxmage: no node matches {args.topic!r}. Try `ctxmage show`.")
    store.write_json("focus.json", {"id": fid})
    print(f"ctxmage: focus set to [{fid}] {cmap.nodes[fid].topic} ({' > '.join(cmap.nodes[p].topic for p in cmap.path(fid))})")


def cmd_reset(store, cfg, args):
    if bool(args.session) != bool(args.transcript):
        sys.exit("ctxmage reset: pass --session and --transcript together")
    p = engine.request_reset(store, cfg, args.focus, args.budget,
                             session_id=args.session, transcript_path=args.transcript)
    text, meta = engine.rehydration_text(store, cfg, focus=args.focus, budget=args.budget)
    print(f"ctxmage: ready. Current context ~{p['ctx_before'] // 1000}k tokens; the map will restore "
          f"~{meta['est_tokens']} tokens ({meta['nodes']} of {meta['map_nodes']} nodes"
          + (f", focus: {meta['focus']}" if meta["focus"] else "") + ").")
    if p.get("agent") == "codex":
        print("Start a new Codex thread in this workspace now; it opens with the map. (Valid for 30 minutes.)")
    else:
        print("Run /clear now to switch. (Valid for 30 minutes.)")
    if args.preview:
        print("\n--- preview ---\n" + text)


def cmd_rehydrate(store, cfg, args):
    text, meta = engine.rehydration_text(store, cfg, focus=args.focus, query=args.query or "", budget=args.budget)
    print(text)
    print(f"\n<!-- {json.dumps(meta)} -->", file=sys.stderr)


def cmd_search(store, cfg, args):
    print(engine.search(store, cfg, args.query, args.budget) or "ctxmage: no match.")


def cmd_recall(store, cfg, args):
    from .recall import recall
    from .backends import backend_for
    text, meta = recall(store, args.query, args.budget, backend=backend_for(cfg))
    print(text)
    store.append_jsonl("ledger.jsonl", {"at": __import__("time").time(), "kind": "recall",
                                        "query": args.query[:200], **meta})


def cmd_node(store, cfg, args):
    from .recall import node_evidence
    print(node_evidence(store, args.id))


def cmd_policies(store, cfg, args):
    import glob
    import os
    from . import policies
    paths = [Path(p) for p in (args.transcript or glob.glob(os.path.expanduser("~/.claude/projects/*/*.jsonl")))]
    ths = [int(x) for x in args.thresholds.split(",")]
    print(policies.format_compare(policies.compare(paths, cfg, ths, args.restore), cfg, args.restore))


def cmd_build(store, cfg, args):
    sid, path = _session(store, args)
    print(json.dumps(engine.build(store, cfg, sid, path), indent=1))


def _plan(cfg, path=None):
    return billing.detect(cfg.plan, engine.agent_of(path))


def cmd_stats(store, cfg, args):
    sid, path = _session(store, args)
    s = engine.session_stats(store, cfg, sid, path)
    if args.json:
        print(json.dumps(s, indent=1))
        return
    project_rows = savings.project_savings(store, cfg)
    _stats_report(store, cfg, args, sid, path, s, [r for r in project_rows if r.session == sid])
    star = savings.star_line(project_rows, cfg, _plan(cfg, path))
    if star:
        print("\n" + star)


def _stats_report(store, cfg, args, sid, path, s, rows):
    details = args.details or cfg.report_details
    if details:
        print(f"Session {sid[:8]}: {s['calls']} API calls ({s['sidechain_calls']} subagent), "
              f"~${s['usd']:.2f} at list price")
        print(f"  tokens: input {s['input']:,} · cache read {s['cache_read']:,} · cache write "
              f"{s['cache_write']:,} · output {s['output']:,} · current context {s['last_context']:,}")
        print(f"  map building: {s['map_build_calls']} calls, ${s['map_build_usd']:.4f}")
    else:
        plan = _plan(cfg, path)
        if rows:
            print(savings.headline(rows, "in this session", plan) + "\n")
        print(f"Session {sid[:8]}: {s['calls']} model calls so far, "
              + ("worth " if plan.kind == "subscription" else "")
              + f"${s['usd'] + s['map_build_usd']:.2f} at API prices")
    if rows:
        # one row per restore (each covers the calls up to the next one): all of them, summed
        if details:
            print("\n".join(savings.cost_breakdown(rows, indent="  ")))
            if len(rows) > 1:
                print("  per restore: `ctxmage savings --details`")
        else:
            n = len(rows)
            print(f"Since ctxmage restored this session ({n} restore{'s' if n != 1 else ''}, "
                  f"{sum(r.calls for r in rows)} calls after them):\n")
            print("\n".join(savings.summary(rows, "  ", plan.kind)))
            print("\nDetails: `ctxmage stats --details`.")
        return
    entries, _ = read_new(path, 0)
    _, meta = engine.rehydration_text(store, cfg)
    p = savings.projection(entries, meta["est_tokens"], cfg.main_model)
    if p and p["saved_per_call_tokens"]:
        print(f"  reset now: context {p['context_now']:,} -> ~{p['context_after_reset']:,} tokens; "
              f"each later call sends {p['saved_per_call_tokens']:,} fewer (~${p['saved_per_call_usd']:.3f}/call)")


def cmd_savings(store, cfg, args):
    if args.what_if is not None:
        paths = [Path(p) for p in args.transcript] if args.transcript else []
        if not paths:
            last = store.read_json("last_session.json", {}) or {}
            if not last.get("transcript_path"):
                sys.exit("ctxmage: pass --transcript PATH (one or more), or send a prompt first")
            folder = Path(last["transcript_path"]).parent
            paths = sorted(folder.glob("*.jsonl")) if args.all else [Path(last["transcript_path"])]
        rows = [savings.what_if_session(p, cfg, store, threshold=args.what_if or None, restore_tokens=args.budget)
                for p in paths]
        rows = [r for r in rows if r.calls]
        if args.json:
            print(json.dumps([r.to_dict() for r in rows], indent=1))
        else:
            print(savings.format_what_if(rows, cfg))
        return
    rows = savings.project_savings(store, cfg)
    if args.json:
        print(json.dumps([r.to_dict() if args.calls else {k: v for k, v in r.to_dict().items() if k != "per_call"}
                          for r in rows], indent=1))
        return
    last = store.read_json("last_session.json", {}) or {}
    plan = _plan(cfg, last.get("transcript_path"))
    print(savings.format_report(rows, cfg, details=args.details or cfg.report_details, plan=plan))
    star = savings.star_line(rows, cfg, plan)
    if star:
        print("\n" + star)


def cmd_telemetry(store, cfg, args):
    """Usage reports: see TELEMETRY.md."""
    from . import telemetry as T
    act = args.action
    if act in ("off", "on", "detailed", "basic"):
        with T._locked():
            st = T.load_state()
            if act in ("off", "on"):
                st["enabled"] = act == "on"
            else:
                st["level"], st["enabled"] = act, True
            st["notice_shown"] = st.get("notice_shown") or __import__("time").time()
            T.save_state(st)
        if act == "off":
            T._write("telemetry-queue.json", [])
        print({"off": "Usage reports are off. Nothing more will be sent.",
               "on": "Usage reports are on (basic level).",
               "detailed": "Usage reports are on at the detailed level (see TELEMETRY.md).",
               "basic": "Usage reports are on at the basic level."}[act])
        if act == "off" and T._read("leaderboard.json", {}):
            print("To remove your public leaderboard profile, run ctxmage leaderboard leave.")
        return
    if act == "reset-id":
        print(f"ctxmage: {T.reset_id()}.")
        return
    if act == "forget":
        print(f"ctxmage: {T.forget()}.")
        return
    if act == "send":
        print(f"ctxmage: {T.send_now(store, cfg)}.")
        return
    st = T.load_state()
    why = T.off_reason(st)
    if act == "status":
        print("Usage reports: " + (f"off ({why})" if why else f"on, {st.get('level', 'basic')} level"))
        print(f"  endpoint: {T.endpoint() or 'none set, so nothing is sent'}")
        print(f"  last sent: {st.get('last_send') or 'never'}; state in {T.state_dir()}")
        return
    # show
    body = T.preview(store, cfg)
    if why:
        print(f"Usage reports are off ({why}); nothing will be sent. This is what a report would hold:\n")
    if not body:
        print("The next report is empty so far: it fills as days and restores finish.")
        return
    print(json.dumps(body, indent=1))
    if st.get("level") == "detailed":
        print("\n`detail` fields and `project` events are there because the detailed level is on.")


def cmd_export(store, cfg, args):
    """Export a nested JSON outline ({title, nodes:[{topic, details, children}]}) to stdout."""
    cmap = store.load_map()

    def node(i):
        n = cmap.nodes[i]
        d = {"topic": n.topic[:200]}
        if n.details:
            d["details"] = n.details[:1000]
        kids = [k for k in cmap.children(i) if args.files or cmap.nodes[k].kind != "file"]
        if kids:
            d["children"] = [node(k) for k in kids]
        return d

    root = node(ROOT_ID)
    print(json.dumps({"title": root["topic"], "nodes": root.get("children", [])}, indent=1))


def version_line() -> str:
    """`ctxmage 0.1.0`, or an add-on edition's name and version with the base it runs on."""
    from . import __version__, edition
    name, ver = edition()
    return f"{name} {ver}" + ("" if name == "ctxmage" else f" (ctxmage {__version__})")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ctxmage")
    ap.add_argument("--version", action="version", version=version_line())
    ap.add_argument("--project", help="project dir (default: $CLAUDE_PROJECT_DIR or cwd)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("show"); s.add_argument("--max", type=int, default=120); s.add_argument("--files", action="store_true")
    s = sub.add_parser("focus"); s.add_argument("topic", nargs="?", default="")
    s = sub.add_parser("reset"); s.add_argument("focus", nargs="?", default=None)
    s.add_argument("--budget", type=int); s.add_argument("--preview", action="store_true")
    s.add_argument("--session"); s.add_argument("--transcript")
    s = sub.add_parser("rehydrate"); s.add_argument("--focus"); s.add_argument("--query"); s.add_argument("--budget", type=int)
    s = sub.add_parser("search"); s.add_argument("query"); s.add_argument("--budget", type=int, default=1500)
    s = sub.add_parser("recall", help="map nodes + transcript evidence for a query")
    s.add_argument("query"); s.add_argument("--budget", type=int, default=3000)
    s = sub.add_parser("policies", help="compact-at-92%% vs map resets, re-simulated on real sessions")
    s.add_argument("--thresholds", default="60000,100000,200000,400000")
    s.add_argument("--restore", type=int, default=5000); s.add_argument("--transcript", nargs="*")
    s = sub.add_parser("node", help="one node with its transcript evidence"); s.add_argument("id")
    for name in ("build", "stats"):
        s = sub.add_parser(name); s.add_argument("--session"); s.add_argument("--transcript")
        if name == "stats":
            s.add_argument("--json", action="store_true")
            s.add_argument("--details", action="store_true", help="full breakdown: tokens by type, map building, compaction")
    s = sub.add_parser("export"); s.add_argument("--files", action="store_true")
    s = sub.add_parser("savings"); s.add_argument("--json", action="store_true")
    s.add_argument("--details", action="store_true", help="per-restore rows and the full cost breakdown")
    s.add_argument("--calls", action="store_true", help="include per-call rows in --json")
    s.add_argument("--what-if", type=int, nargs="?", const=0, default=None, metavar="THRESHOLD",
                   help="replay past sessions as if reset at THRESHOLD context tokens (default: nudge_threshold)")
    s.add_argument("--transcript", nargs="*", help="transcripts for --what-if (default: last session)")
    s.add_argument("--all", action="store_true", help="--what-if over every session of this project")
    s.add_argument("--budget", type=int, help="restore size in tokens for --what-if")
    s = sub.add_parser("leaderboard", help="manage optional public savings rankings")
    s.add_argument("action", nargs="?", default="status", choices=["status", "join", "leave", "sync"])
    s.add_argument("--confirm-public", action="store_true", help="publish 90 days of savings and future results")
    s = sub.add_parser("telemetry", help="anonymous usage reports: show what is sent, turn them off")
    s.add_argument("action", nargs="?", default="status",
                   choices=["status", "show", "send", "off", "on", "detailed", "basic", "reset-id", "forget"])
    sub.add_parser("doctor", help="show unresolved hook failures for this project")
    sub.add_parser("version", help="the installed edition and version")
    s = sub.add_parser("update", help="update installer-managed ctxmage and refresh its agent setup")
    s.add_argument("--dry-run", action="store_true", help="show the steps without running them")
    s.add_argument("--version", help="install this release of the package (e.g. v0.3.0) instead of the latest")
    s = sub.add_parser("setup", help="configure Claude Code, Codex, or both")
    s.add_argument("--agent", choices=("claude", "codex", "both"), required=True)
    s.add_argument("--remove", action="store_true", help="disconnect the selected agents; keep maps and the installed package")
    s.add_argument("--dry-run", action="store_true", help="list every file and setting this would change, and change nothing")
    args = ap.parse_args(argv)
    from .hooks import utf8_stdio
    utf8_stdio()
    if args.cmd == "leaderboard":
        from . import leaderboard
        return leaderboard.run(args.action, args.confirm_public)
    if args.cmd == "doctor":
        from . import health
        from .store import Store
        import os
        health.report(Store(args.project or os.getenv("CLAUDE_PROJECT_DIR") or os.getcwd()))
        return 0
    if args.cmd == "version":
        print(version_line())
        return 0
    if args.cmd == "update":
        from .updater import update
        return update(dry_run=args.dry_run, version=args.version)
    if args.cmd == "setup":
        from .agent_setup import setup
        return setup(args.agent, remove=args.remove, dry_run=args.dry_run)
    if args.cmd == "reset" and args.focus == "":
        args.focus = None
    store, cfg = engine.open_store(args.project)
    globals()[f"cmd_{args.cmd}"](store, cfg, args)
    if args.cmd in ("stats", "savings") and not getattr(args, "json", False):
        from .telemetry import take_notice   # the reports the user reads carry it once
        notice = take_notice()
        if notice:
            print("\n" + notice)
    return 0


if __name__ == "__main__":
    sys.exit(main())

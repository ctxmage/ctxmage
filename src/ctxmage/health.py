"""Local hook diagnostics. Keep error text and transcript content out of notices."""
import time

THRESHOLD = 3


def record(store, sid, event, error=None):
    path = store.session_file(sid, "health.json")
    if not error and not store.p(path).exists():
        return
    with store.lock(store.session_file(sid, "health.lock")):
        state = store.read_json(path, {})
        if error:
            item = state.setdefault(event, {"failures": 0})
            item.update(failures=item["failures"] + 1, error=error, at=time.time())
        elif not state.pop(event, None):
            return
        if state:
            store.write_json(path, state)
        else:
            store.p(path).unlink(missing_ok=True)


def warning(store, sid):
    path = store.session_file(sid, "health.json")
    if not store.p(path).exists():
        return None
    with store.lock(store.session_file(sid, "health.lock")):
        state = store.read_json(path, {})
        failed = [name for name, item in state.items()
                  if item["failures"] >= THRESHOLD and not item.get("warned")]
        if failed:
            for name in failed:
                state[name]["warned"] = True
            store.write_json(path, state)
            return (f"ctxmage: {', '.join(failed)} failed repeatedly. The map may be incomplete. "
                    "Run ctxmage doctor in this project for details.")


def report(store):
    found = False
    for path in sorted(store.dir.glob("sessions/*/health.json")):
        for event, item in store.read_json(str(path.relative_to(store.dir)), {}).items():
            found = True
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(item["at"]))
            print(f"{when}  session {path.parent.name[:8]}  {event}  "
                  f"{item['failures']} consecutive failures ({item['error']})")
    if found:
        print("Check .ctxmage/errors.log locally for exceptions and hook.log for builder fallbacks.")
    else:
        print("No unresolved hook failures recorded in this project.")

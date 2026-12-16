"""The context map: nodes + edges for one project, persisted under <project>/.ctxmage/.

Hierarchy edges via `parent` plus labelled relation edges, so exporting to an outline or
mind-map app is a straight conversion.

Writers never delete. The builder *proposes* ops with temporary keys; `apply_ops`
validates them, assigns real ids and appends the accepted ops to ops.jsonl.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path


try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt


def _lock_file(fh) -> None:
    if fcntl is not None:
        fcntl.flock(fh, fcntl.LOCK_EX)
        return
    fh.seek(0)
    while True:  # LK_LOCK gives up after ~10 s; hooks may wait longer for a running build
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            return
        except OSError:
            time.sleep(0.1)


def _try_lock(fh, timeout: float) -> bool:
    """Use nonblocking OS locks so the hook can keep its own deadline."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            if fcntl is not None:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(0.05, left))


def _unlock_file(fh) -> None:
    if fcntl is not None:
        fcntl.flock(fh, fcntl.LOCK_UN)
        return
    fh.seek(0)
    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def _replace(src: Path, dst: Path) -> None:
    """Atomic rename. Windows refuses to replace a file another process has open for a moment
    (a reader, a virus scanner), so retry briefly there."""
    for attempt in range(50):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 49:
                raise
            time.sleep(0.05)

KINDS = ("goal", "topic", "decision", "task", "finding", "file", "question")
STATUSES = ("open", "done", "superseded")
ROOT_ID = "root"
FILES_ID = "files"

MAX_ADDS_PER_TURN = 16
MAX_TOPIC = 120
MAX_DETAILS = 600
MAX_KEYWORDS = 160


@dataclass
class MapNode:
    id: str
    kind: str
    topic: str
    details: str = ""
    parent: str | None = None
    keywords: str = ""        # search-only synonyms from the builder; not shown in restores
    status: str = "open"
    evidence: list[str] = field(default_factory=list)   # transcript uuids
    session: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass
class MapEdge:
    source: str
    target: str
    label: str = "related"


def _clip(s: str | None, n: int) -> str:
    s = re.sub(r"\s+", " ", (s or "")).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


class ContextMap:
    def __init__(self, title: str = "Session map"):
        now = time.time()
        self.nodes: dict[str, MapNode] = {
            ROOT_ID: MapNode(ROOT_ID, "goal", title, created_at=now, updated_at=now),
        }
        self.edges: list[MapEdge] = []
        self.order: list[str] = [ROOT_ID]
        self.applied = {}

    # ---- persistence ---------------------------------------------------
    def to_dict(self) -> dict:
        return {"version": 1, "applied": self.applied, "nodes": [asdict(self.nodes[i]) for i in self.order],
                "edges": [asdict(e) for e in self.edges]}

    @classmethod
    def from_dict(cls, d: dict) -> "ContextMap":
        m = cls.__new__(cls)
        m.applied = d.get("applied", {})
        m.nodes, m.order = {}, []
        for nd in d.get("nodes", []):
            n = MapNode(**nd)
            m.nodes[n.id] = n
            m.order.append(n.id)
        m.edges = [MapEdge(**e) for e in d.get("edges", [])]
        if ROOT_ID not in m.nodes:
            raise ValueError("map has no root node")
        return m

    # ---- queries -------------------------------------------------------
    def children(self, nid: str) -> list[str]:
        return [i for i in self.order if self.nodes[i].parent == nid]

    def path(self, nid: str) -> list[str]:
        out, cur = [], self.nodes[nid].parent
        while cur is not None:
            out.append(cur)
            cur = self.nodes[cur].parent
        return list(reversed(out))

    def depth(self, nid: str) -> int:
        return len(self.path(nid))

    def outline(self, max_nodes: int = 200, include_files: bool = False) -> str:
        """Compact outline for the builder prompt: `id [kind/status] topic`, indented by depth.
        Most recently updated nodes win when over max_nodes."""
        ids = [i for i in self.order if include_files or self.nodes[i].kind != "file"]
        if len(ids) > max_nodes:
            keep = set(sorted(ids, key=lambda i: -self.nodes[i].updated_at)[:max_nodes])
            for i in list(keep):
                keep.update(self.path(i))
            ids = [i for i in ids if i in keep]
        lines = []
        for i in self._dfs(ids):
            n = self.nodes[i]
            st = "" if n.status == "open" else f"/{n.status}"
            lines.append(f"{'  ' * self.depth(i)}{i} [{n.kind}{st}] {n.topic}")
        return "\n".join(lines)

    def _dfs(self, ids: list[str]) -> list[str]:
        allowed = set(ids)
        out, stack = [], [ROOT_ID]
        while stack:
            i = stack.pop()
            if i in allowed:
                out.append(i)
            stack.extend(reversed(self.children(i)))
        return out

    # ---- mutation ------------------------------------------------------
    def _new_id(self, topic: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")[:24] or "n"
        nid = f"{slug}-{uuid.uuid4().hex[:4]}"
        return nid if nid not in self.nodes else self._new_id(topic)

    def ensure_files_hub(self) -> str:
        if FILES_ID not in self.nodes:
            now = time.time()
            self.nodes[FILES_ID] = MapNode(FILES_ID, "topic", "Files in play", parent=ROOT_ID,
                                           created_at=now, updated_at=now)
            self.order.append(FILES_ID)
        return FILES_ID

    def apply_ops(self, ops: dict, *, session: str = "", evidence: list[str] | None = None) -> dict:
        """Validate and apply builder ops. Returns the *accepted* ops with real ids.

        ops = {"title": str|None,
               "add":    [{"key", "kind", "topic", "details", "parent"}],   # parent: id or key
               "update": [{"id", "topic"?, "details"?, "status"?}],
               "link":   [{"from", "to", "label"}]}                         # id or key
        """
        now, ev = time.time(), list(evidence or [])
        keymap: dict[str, str] = {}
        accepted = {"add": [], "update": [], "link": [], "rejected": []}

        def resolve(ref):
            if ref is None:
                return None
            return keymap.get(ref, ref if ref in self.nodes else None)

        if ops.get("title"):
            self.nodes[ROOT_ID].topic = _clip(ops["title"], MAX_TOPIC)

        for a in (ops.get("add") or [])[:MAX_ADDS_PER_TURN]:
            topic = _clip(a.get("topic"), MAX_TOPIC)
            kind = a.get("kind") if a.get("kind") in KINDS else "topic"
            if not topic:
                accepted["rejected"].append({"op": "add", "why": "empty topic", **a})
                continue
            parent = resolve(a.get("parent")) or ROOT_ID
            nid = self._new_id(topic)
            if a.get("key"):
                keymap[str(a["key"])] = nid
            self.nodes[nid] = MapNode(nid, kind, topic, _clip(a.get("details"), MAX_DETAILS),
                                      parent=parent, keywords=_clip(a.get("keywords"), MAX_KEYWORDS), evidence=ev, session=session,
                                      created_at=now, updated_at=now)
            self.order.append(nid)
            self._touch_ancestors(nid, now)
            accepted["add"].append({"id": nid, "kind": kind, "topic": topic, "parent": parent})

        for u in ops.get("update") or []:
            nid = resolve(u.get("id"))
            if nid is None or nid == ROOT_ID and u.get("status"):
                accepted["rejected"].append({"op": "update", "why": "unknown id", **u})
                continue
            n = self.nodes[nid]
            if u.get("topic"):
                n.topic = _clip(u["topic"], MAX_TOPIC)
            if u.get("details"):
                n.details = _clip(u["details"], MAX_DETAILS)
            if u.get("keywords"):
                n.keywords = _clip(u["keywords"], MAX_KEYWORDS)
            if u.get("status") in STATUSES:
                n.status = u["status"]
            n.evidence = (n.evidence + ev)[-20:]
            n.updated_at = now
            self._touch_ancestors(nid, now)
            accepted["update"].append({"id": nid, **{k: v for k, v in u.items() if k != "id"}})

        for l in ops.get("link") or []:
            s, t = resolve(l.get("from")), resolve(l.get("to"))
            if s is None or t is None or s == t:
                accepted["rejected"].append({"op": "link", "why": "unknown endpoint", **l})
                continue
            label = _clip(l.get("label") or "related", 40)
            if not any(e.source == s and e.target == t and e.label == label for e in self.edges):
                self.edges.append(MapEdge(s, t, label))
                if label == "supersedes":
                    self.nodes[t].status = "superseded"
                accepted["link"].append({"from": s, "to": t, "label": label})
        return accepted

    def touch_file(self, path: str, *, session: str = "", evidence: list[str] | None = None,
                   linked_to: list[str] | None = None) -> str:
        """Deterministic file node under the Files hub (no LLM needed)."""
        hub, now = self.ensure_files_hub(), time.time()
        for i in self.children(hub):
            if self.nodes[i].topic == path:
                n = self.nodes[i]
                n.updated_at = now
                n.evidence = (n.evidence + list(evidence or []))[-20:]
                break
        else:
            i = self._new_id(Path(path).name)
            self.nodes[i] = MapNode(i, "file", path, parent=hub, evidence=list(evidence or []),
                                    session=session, created_at=now, updated_at=now)
            self.order.append(i)
        for src in linked_to or []:
            if src in self.nodes and not any(e.source == src and e.target == i for e in self.edges):
                self.edges.append(MapEdge(src, i, "touches"))
        return i

    def _touch_ancestors(self, nid: str, now: float) -> None:
        for a in self.path(nid):
            self.nodes[a].updated_at = max(self.nodes[a].updated_at, now)


# ---- on-disk store --------------------------------------------------------

class Store:
    """Project state files and an exclusive lock for coordinated map updates."""

    def __init__(self, project_dir: str | os.PathLike):
        self.project = Path(project_dir)
        self.dir = self.project / ".ctxmage"

    def p(self, name: str) -> Path:
        return self.dir / name

    def session_file(self, sid: str, name: str) -> str:
        # Session IDs originate outside ctxmage. Never use them as paths.
        return f"sessions/{hashlib.sha256(sid.encode()).hexdigest()}/{name}"

    @contextlib.contextmanager
    def lock(self, name=".lock", *, timeout=None):
        self.dir.mkdir(parents=True, exist_ok=True)
        gi = self.p(".gitignore")
        if not gi.exists():
            gi.write_text("*\n", encoding="utf-8")
        self.p(name).parent.mkdir(parents=True, exist_ok=True)
        with open(self.p(name), "a+b") as fh:
            if timeout is None:
                _lock_file(fh)
            elif not _try_lock(fh, timeout):
                yield False
                return
            try:
                yield True
            finally:
                _unlock_file(fh)

    def load_map(self) -> ContextMap:
        f = self.p("map.json")
        if f.exists():
            return ContextMap.from_dict(json.loads(f.read_text(encoding="utf-8")))
        return ContextMap(title=self.project.name)

    def save_map(self, m: ContextMap) -> None:
        self._atomic_write("map.json", json.dumps(m.to_dict(), indent=1))

    def read_json(self, name: str, default=None):
        f = self.p(name)
        try:
            return json.loads(f.read_text(encoding="utf-8")) if f.exists() else default
        except json.JSONDecodeError:
            return default

    def write_json(self, name: str, obj) -> None:
        self._atomic_write(name, json.dumps(obj, indent=1))

    def append_jsonl(self, name: str, obj: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.p(name), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj) + "\n")

    def read_jsonl(self, name: str) -> list[dict]:
        f = self.p(name)
        if not f.exists():
            return []
        out = []
        for line in f.read_text(encoding="utf-8").splitlines():
            with contextlib.suppress(json.JSONDecodeError):
                out.append(json.loads(line))
        return out

    def _atomic_write(self, name: str, text: str) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        target = self.p(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            _replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)

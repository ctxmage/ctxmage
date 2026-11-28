"""Recall: find the exact transcript text behind the map.

The map is a lossy index; the evidence store (segments.jsonl) keeps each built segment
with generous excerpts of tool results and written docs. `recall(query)` returns the map
nodes that match plus the best-matching evidence passages, within a token budget. Ranking
fuses BM25 with the backend's dense similarity (when the backend has one, e.g. local
embeddings cached in the store) by reciprocal rank, so a question phrased in other words than
the transcript still finds it; passages whose segment is evidence for a matching node get a
boost. No model call, no network. With the local backend, or a backend without
embeddings, it ranks by BM25 alone.
"""

from __future__ import annotations

from collections import Counter

from .backends import Backend, backend_for
from .config import load_config
from .lexical import bm25 as _bm25
from .lexical import terms as _terms
from .store import ROOT_ID, Store

SEGMENTS = "segments.jsonl"
PASSAGE_CHARS = 900
CHARS_PER_TOKEN = 2.3          # rendered transcript text


def passages(store: Store) -> list[dict]:
    """Split every segment into ~PASSAGE_CHARS windows on line boundaries."""
    out = []
    for seg in store.read_jsonl(SEGMENTS):
        user = seg["text"].split("\n", 1)[0][:200]
        buf, n = [], 0
        for line in seg["text"].split("\n"):
            while len(line) > PASSAGE_CHARS * 2:   # one huge line (a table, a JSON blob)
                buf.append(line[:PASSAGE_CHARS])
                line = line[PASSAGE_CHARS:]
                out.append({"seg": seg["id"], "user": user, "text": "\n".join(buf)})
                buf, n = [], 0
            buf.append(line)
            n += len(line) + 1
            if n >= PASSAGE_CHARS:
                out.append({"seg": seg["id"], "user": user, "text": "\n".join(buf)})
                buf, n = [], 0
        if "".join(buf).strip():
            out.append({"seg": seg["id"], "user": user, "text": "\n".join(buf)})
    return out


def _fuse(*lists: list[float] | None, k: int = 60) -> list[float]:
    """Reciprocal-rank fusion. A BM25 score of 0 (no shared word) gives no rank credit."""
    lists = [l for l in lists if l]
    n = len(lists[0]) if lists else 0
    out = [0.0] * n
    for li, l in enumerate(lists):
        order = sorted(range(n), key=lambda i: -l[i])
        for r, i in enumerate(order):
            if li == 0 and l[i] <= 0:   # first list is BM25
                continue
            out[i] += 1.0 / (k + r + 1)
    return out


def recall(store: Store, query: str, budget: int = 3000, node_share: float = 0.25,
           use_map: bool = True, backend: Backend | None = None) -> tuple[str, dict]:
    """Matching map nodes (breadcrumbs) then evidence passages, within `budget` tokens.

    use_map=False ranks transcript passages only (no map nodes, no node boost): the
    benchmark's recall-without-a-map baseline."""
    backend = backend or backend_for(load_config(store.dir))
    cmap = store.load_map()
    qt = _terms(query)
    nodes = [n for n in cmap.nodes.values() if n.id != ROOT_ID and n.kind != "file"] if use_map else []
    ntexts = [_terms(" ".join(cmap.nodes[i].topic for i in cmap.path(n.id)[1:] + [n.id]) + " " + n.details + " " + n.keywords)
              for n in nodes]
    nbm = _bm25(ntexts, qt) if nodes else []
    ncos = backend.similarity(store, [" ".join(cmap.nodes[i].topic for i in cmap.path(n.id)[1:] + [n.id]) + ": " + n.details
                         + " " + n.keywords for n in nodes], query) if nodes else None
    nscore = _fuse(nbm, ncos)
    top_nodes = [n for s, n in sorted(zip(nscore, nodes), key=lambda x: -x[0]) if s > 0][:8]
    seg_boost: Counter = Counter()
    for rank, n in enumerate(top_nodes):
        for ev in n.evidence:
            if ev.startswith("seg:"):
                seg_boost[ev[4:]] += 1.0 / (1 + rank)

    lines, used = [], 0
    max_chars = int(budget * CHARS_PER_TOKEN)
    node_chars = int(max_chars * node_share)
    for n in top_nodes:
        path = " > ".join(cmap.nodes[i].topic for i in cmap.path(n.id)[1:] + [n.id])
        st = "" if n.status == "open" else f", {n.status}"
        line = f"- {path}: ({n.kind}{st}) {n.details}"
        if used + len(line) > node_chars:
            break
        lines.append(line)
        used += len(line) + 1
    out = ["## Map nodes"] + lines if lines else []

    ps = passages(store)
    pbm = _bm25([_terms(p["text"]) for p in ps], qt) if ps else []
    pcos = backend.similarity(store, [p["text"] for p in ps], query) if ps else None
    pscore = _fuse(pbm, pcos)
    top = max(pscore, default=0) or 1.0
    ranked = sorted(range(len(ps)), key=lambda i: -(pscore[i] / top + 0.3 * seg_boost.get(ps[i]["seg"], 0)
                                                   if pscore[i] > 0 else 0))
    picked = []
    for i in ranked:
        if pscore[i] <= 0:
            break
        p = ps[i]
        block = f"[{p['seg']}] {p['text'].strip()}"
        if used + len(block) > max_chars:
            if used > max_chars * 0.9:
                break
            continue
        picked.append(block)
        used += len(block) + 2
    if picked:
        out += ["", "## Transcript evidence (excerpts from before the reset, best match first)"] + picked
    text = "\n".join(out) if out else "(nothing in the map or evidence store matches)"
    return text, {"nodes": len(lines), "passages": len(picked), "chars": len(text),
                  "ranking": "bm25+embed" if (ncos or pcos) else "bm25", "backend": backend.name,
                  "est_tokens": int(len(text) / CHARS_PER_TOKEN), "segments": len({p["seg"] for p in ps})}


def node_evidence(store: Store, node_id: str, max_chars: int = 8000) -> str:
    cmap = store.load_map()
    n = cmap.nodes.get(node_id)
    if n is None:
        return f"no node {node_id!r}"
    path = " > ".join(cmap.nodes[i].topic for i in cmap.path(n.id)[1:] + [n.id])
    segs = {ev[4:] for ev in n.evidence if ev.startswith("seg:")}
    out = [f"{n.id} [{n.kind}/{n.status}] {path}", n.details, ""]
    for seg in store.read_jsonl(SEGMENTS):
        if seg["id"] in segs:
            out.append(f"--- evidence {seg['id']} ---\n{seg['text']}")
    text = "\n".join(out)
    return text if len(text) <= max_chars else text[:max_chars] + "\n…[truncated]"

"""local backend: no dependencies beyond the standard library, nothing leaves the machine.

Selection: pinned nodes, then BM25 seeds over each node's path text with their linked
neighbours, then the most recently updated nodes to fill the budget. Rendered as
breadcrumb lines (`[n] path > topic: (kind) details`). Recall is BM25 only.
"""

from __future__ import annotations

from ..lexical import bm25, terms
from ..store import FILES_ID, ROOT_ID, ContextMap
from .base import Backend, Selection

CHARS_PER_CLAUDE_TOKEN = 2.4   # breadcrumb text; conservative so the restore stays in budget
CLAUDE_PER_TIKTOKEN = 1.5


def _kept(cmap: ContextMap) -> list[str]:
    return [i for i, n in cmap.nodes.items()
            if i not in (ROOT_ID, FILES_ID) and n.kind != "file" and n.status != "superseded"]


def _path(cmap: ContextMap, nid: str) -> str:
    return " > ".join(cmap.nodes[i].topic for i in cmap.path(nid)[1:] + [nid])


def _line(cmap: ContextMap, nid: str, alias: int) -> str:
    n = cmap.nodes[nid]
    tag = n.kind + ("" if n.status == "open" else f", {n.status}")
    return f"[{alias}] {_path(cmap, nid)}: ({tag}) {n.details}".rstrip()


class LocalBackend(Backend):
    name = "local"

    def __init__(self, seed_k: int = 4):
        self.seed_k = seed_k

    def rank(self, cmap: ContextMap, query: str, pinned: list[str]) -> list[str]:
        ids = _kept(cmap)
        keep = set(ids)
        order: list[str] = []
        seen: set[str] = set()

        def add(i):
            if i in keep and i not in seen:
                seen.add(i)
                order.append(i)

        for p in pinned:
            add(p)
        qt = terms(query)
        if qt and ids:
            docs = [terms(_path(cmap, i) + " " + cmap.nodes[i].details + " " + cmap.nodes[i].keywords)
                    for i in ids]
            scores = bm25(docs, qt)
            hits = [ids[k] for k in sorted(range(len(ids)), key=lambda k: -scores[k]) if scores[k] > 0]
            for rank, i in enumerate(hits):
                add(i)
                if rank < self.seed_k:   # one hop along links from the strongest seeds
                    for e in cmap.edges:
                        if e.source == i:
                            add(e.target)
                        elif e.target == i:
                            add(e.source)
        for i in sorted(ids, key=lambda i: -cmap.nodes[i].updated_at):
            add(i)
        return order

    def select(self, cmap, query, budget_tokens, pinned=None):
        pinned = [p for p in (pinned or []) if p in cmap.nodes and p != ROOT_ID]
        ranked = self.rank(cmap, query or cmap.nodes[ROOT_ID].topic, pinned)
        if not ranked:
            return Selection("", [], 0, 0, pinned)
        max_chars = int(budget_tokens * CHARS_PER_CLAUDE_TOKEN)
        picked, used = [], 0
        for i in ranked:
            cost = len(_line(cmap, i, 99)) + 1
            if used + cost > max_chars:
                if used > max_chars * 0.9:
                    break
                continue
            picked.append(i)
            used += cost
        pos = {i: k for k, i in enumerate(cmap._dfs(list(cmap.order)))}
        doc = sorted(picked, key=pos.__getitem__)
        text = "\n".join(_line(cmap, i, a) for a, i in enumerate(doc))
        est = int(len(text) / CHARS_PER_CLAUDE_TOKEN)
        trace = [{"rank": r, "node": i} for r, i in enumerate(picked)]
        return Selection(text, doc, int(est / CLAUDE_PER_TIKTOKEN), est, pinned, trace)

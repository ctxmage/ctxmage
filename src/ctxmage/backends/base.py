"""The backend contract: everything ctxmage needs from a retrieval engine.

The shell (hooks, CLI, transcript parsing, the store, the builder, recall's evidence store)
never imports a retrieval library directly. It asks a backend for two things:

- `select(cmap, query, budget_tokens, pinned) -> Selection`: the map nodes that go into a
  restore, already rendered as breadcrumb lines and packed under the budget (Claude tokens).
- `similarity(store, texts, query) -> list[float] | None`: a dense relevance score per text,
  fused with BM25 by `recall`. None means "lexical only".

The built-in backend runs locally. Extensions receive the map during selection and
passage text during similarity scoring; their documentation should explain any network use.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Selection:
    text: str
    node_ids: list[str]
    tiktoken_tokens: int          # backend's own measure (an estimate where tiktoken isn't used)
    est_claude_tokens: int
    pinned: list[str] = field(default_factory=list)
    trace: list[dict] = field(default_factory=list)


class Backend:
    name = "base"
    priority = 0   # `auto` picks the installed backend with the highest priority (local is the fallback)

    def select(self, cmap, query: str, budget_tokens: int,
               pinned: list[str] | None = None) -> Selection:
        raise NotImplementedError

    def similarity(self, store, texts: list[str], query: str) -> list[float] | None:
        return None

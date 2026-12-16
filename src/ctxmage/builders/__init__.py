"""Builders turn one transcript turn into map ops.

Every builder has the same contract: `build(turn, cmap) -> (ops, [Usage])`, where ops is
the dict accepted by `ContextMap.apply_ops`. File nodes are always added deterministically
(free) by `update_map`, so builders only handle the semantic layer.

ctxmage ships one builder, `heuristic`: it reads each turn's structure, needs no API key and
makes no model calls. Another package can supply a different builder by registering a factory
in the `ctxmage.builders` entry-point group:

    [project.entry-points."ctxmage.builders"]
    mybuilder = "my_package.builder:make"

The factory takes the Config and returns a builder, or raises to say it can't run here (for
example no credentials); ctxmage then uses the heuristic builder and notes why in the build
summary. If several are installed, the first by name that loads is used.
"""

from __future__ import annotations

from ..pricing import Usage
from ..store import ContextMap
from ..transcript import Turn
from .heuristic import HeuristicBuilder

GROUP = "ctxmage.builders"


class Builder:
    name = "base"

    def build(self, turn: Turn, cmap: ContextMap) -> tuple[dict, list[Usage]]:
        raise NotImplementedError


def registered() -> dict:
    """name -> entry point, for every installed builder."""
    from importlib.metadata import entry_points
    return {ep.name: ep for ep in sorted(entry_points(group=GROUP), key=lambda e: e.name)}


def builder_for(cfg) -> tuple[object, str]:
    """(builder, note): an installed builder if one can run, else the heuristic one."""
    notes = []
    for name, ep in registered().items():
        try:
            builder = ep.load()(cfg)
        except Exception as e:  # missing key, missing dependency, bad install: never break a session
            notes.append(f"{name} builder unavailable ({type(e).__name__}: {e})"[:200])
            continue
        if builder is not None:
            return builder, ""
    return HeuristicBuilder(), "; ".join(notes)


def update_map(cmap: ContextMap, turn: Turn, builder, *, session: str = "",
               evidence: list[str] | None = None) -> tuple[dict, list[Usage]]:
    """Apply one turn: semantic ops from the builder, then deterministic file nodes.
    Falls back to the heuristic builder if the builder fails."""
    ops, usages = propose(cmap, turn, builder)
    return apply_proposal(cmap, turn, ops, session, evidence), usages


def propose(cmap, turn, builder):
    """Run potentially remote work against a snapshot, outside the project lock."""
    usages: list[Usage] = []
    try:
        ops, usages = builder.build(turn, cmap)
        if not ops:
            raise ValueError(usages[-1].error if usages else "empty ops")
    except Exception as e:  # never lose a turn because a model call failed
        ops, _ = HeuristicBuilder().build(turn, cmap)
        ops["_fallback"] = f"{type(e).__name__}: {e}"[:200]
    return ops, usages


def apply_proposal(cmap, turn, ops, session, evidence):
    ev = evidence if evidence is not None else turn.uuids[:1]
    accepted = cmap.apply_ops(ops, session=session, evidence=ev)
    anchors = [a["id"] for a in accepted["add"]] or [u["id"] for u in accepted["update"]][:3]
    for f in turn.files:
        cmap.touch_file(f, session=session, evidence=ev, linked_to=anchors[:3])
    if "_fallback" in ops:
        accepted["fallback"] = ops["_fallback"]
    return accepted


__all__ = ["Builder", "GROUP", "HeuristicBuilder", "builder_for", "registered", "update_map"]

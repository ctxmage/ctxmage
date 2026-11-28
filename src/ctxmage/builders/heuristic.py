"""The built-in builder: no model calls, no API key. One task node per user prompt, plus a rule
node for each standing instruction in it ("from now on ...", "never ...", "every new file
must ..."), wherever in the prompt it appears. Rule nodes are pinned into every restore, so the
next session keeps following them. It never guesses structure: every node goes under the root.
It is also the fallback when an add-on builder fails."""

from __future__ import annotations

import re

from ..store import ContextMap
from ..transcript import Turn

RULE_PREFIX = "Rule: "
MAX_RULES_PER_TURN = 4

_VERBS = ("use|add|write|run|include|keep|put|start|end|make|check|ask|prefer|name|test|format|"
          "commit|push|follow|reply|respond|answer|call|import|log|document|comment|create|"
          "change|touch|delete|remove|edit|modify|merge|deploy|mention|leave|skip|hardcode|print")
RULE = re.compile(
    r"\b(from now on|going forward|from here on|in (the )?future|for all future|"
    r"every (new |single )?\w+ (must|should|has to|needs to)|(must|should) (always|never)|"
    rf"always ({_VERBS})|never ({_VERBS})|(don'?t|do not) ever|make sure (you )?always)\b",
    re.I)
_TAGGED = re.compile(r"<([a-z][\w-]*)[^>]*>.*?</\1>", re.S | re.I)   # system reminders, pasted blocks


def standing_rules(text: str) -> list[str]:
    """The sentences of a prompt that set a lasting rule, in order, without repeats."""
    clean = _TAGGED.sub(" ", text)
    out: list[str] = []
    for part in re.split(r"(?<=[.!?])\s+|\n+", clean):
        s = re.sub(r"^[\s>*\-•\d.)]+", "", part).strip()
        if 8 <= len(s) <= 400 and RULE.search(s) and s not in out:
            out.append(s)
    return out[:MAX_RULES_PER_TURN]


class HeuristicBuilder:
    name = "heuristic"

    def build(self, turn: Turn, cmap: ContextMap):
        first = re.split(r"(?<=[.?!])\s|\n", _TAGGED.sub(" ", turn.user).strip(), maxsplit=1)[0]
        details = turn.assistant[-1][:400] if turn.assistant else ""
        if turn.continuation and turn.uuids and turn.uuids[0]:
            for node in reversed(list(cmap.nodes.values())):
                if node.kind == "task" and node.topic == first[:120] and turn.uuids[0] in node.evidence:
                    return {"update": [{"id": node.id, "details": details or node.details}]}, []
        add = [{"key": "t", "kind": "task", "topic": first[:120], "details": details, "parent": "root"}]
        known = {n.topic for n in cmap.nodes.values() if n.topic.startswith(RULE_PREFIX)}
        for rule in standing_rules(turn.user):
            topic = (RULE_PREFIX + rule)[:120]
            if topic not in known:
                add.append({"kind": "decision", "topic": topic, "details": rule, "parent": "root"})
        return {"add": add}, []

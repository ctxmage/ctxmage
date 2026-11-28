"""Tokenising and BM25, shared by recall and the local backend. Pure Python, no deps."""

from __future__ import annotations

import math
import re
from collections import Counter

_WORD = re.compile(r"[a-z0-9_][a-z0-9_.\-]*[a-z0-9_]|[a-z0-9]")
_STOP = set("""a an and are as at be by can did do does for from had has have how i in is it its
of on or so that the their then there this to was were what when where which who why will with
you your after before about into than also not no yes we our""".split())


def terms(text: str) -> list[str]:
    out = []
    for w in _WORD.findall(text.lower()):
        if w in _STOP:
            continue
        out.append(w)
        if any(c in w for c in "._-"):  # also index the parts of dotted/snake names
            out += [p for p in re.split(r"[._\-]", w) if p and p not in _STOP]
    return out


def bm25(docs: list[list[str]], query: list[str], k1: float = 1.4, b: float = 0.75) -> list[float]:
    n = len(docs) or 1
    avg = sum(len(d) for d in docs) / n or 1
    df = Counter(t for d in docs for t in set(d))
    q = set(query)
    scores = []
    for d in docs:
        tf = Counter(d)
        s = 0.0
        for t in q:
            if t in tf:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                s += idf * tf[t] * (k1 + 1) / (tf[t] + k1 * (1 - b + b * len(d) / avg))
        scores.append(s)
    return scores

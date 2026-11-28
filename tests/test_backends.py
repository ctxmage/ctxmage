"""Backends: the local one needs nothing installed; others are found through entry points."""

import subprocess
import sys

import pytest

from ctxmage import engine
from ctxmage.backends import LocalBackend, make_backend
from ctxmage.config import Config
from ctxmage.recall import recall
from ctxmage.store import ContextMap, Store


def _map():
    m = ContextMap("Billing service")
    ops = {"add": []}
    for t in range(6):
        ops["add"].append({"key": f"t{t}", "kind": "topic", "topic": f"Area {t}",
                           "details": f"area number {t}", "parent": "root"})
        for j in range(5):
            ops["add"].append({"key": f"t{t}d{j}", "kind": "finding", "topic": f"Item {t}.{j}",
                               "details": f"stripe webhook retry {t} {j} " * 3, "parent": f"t{t}"})
    for i in range(0, len(ops["add"]), 12):   # apply_ops caps adds per call
        m.apply_ops({"add": ops["add"][i:i + 12]})
    acc = m.apply_ops({"add": [
        {"key": "x", "kind": "task", "topic": "Fix idempotency keys",
         "details": "Duplicate charges when the webhook retries", "parent": "root"},
        {"key": "y", "kind": "decision", "topic": "Ledger table", "details": "one row per charge",
         "parent": "root"},
        {"key": "z", "kind": "decision", "topic": "Old plan", "details": "idempotency via cron",
         "parent": "root"}],
        "link": [{"from": "x", "to": "y", "label": "needs"}]})
    ids = dict(zip("xyz", (a["id"] for a in acc["add"])))
    assert acc["link"]
    m.nodes[ids["z"]].status = "superseded"
    return m, ids


def test_local_select_ranks_query_hit_follows_links_and_respects_budget():
    m, ids = _map()
    sel = LocalBackend().select(m, "idempotency", 300)
    assert ids["x"] in sel.node_ids and ids["y"] in sel.node_ids   # hit + its linked node
    assert ids["z"] not in sel.node_ids                              # superseded is left out
    assert "Fix idempotency keys: (task) Duplicate charges" in sel.text
    assert sel.text.startswith("[0] ") and sel.est_claude_tokens <= 300
    assert len(sel.node_ids) < len(m.nodes) - 2


def test_local_select_puts_pinned_first_and_fills_by_recency():
    m, ids = _map()
    pinned = next(i for i in m.nodes if m.nodes[i].topic == "Item 2.3")
    sel = LocalBackend().select(m, "", 120, [pinned])
    assert pinned in sel.node_ids and sel.pinned == [pinned]
    assert LocalBackend().select(ContextMap("empty"), "x", 500).text == ""


def test_engine_and_recall_run_on_the_local_backend(tmp_path):
    store = Store(tmp_path / "proj")
    m, _ = _map()
    store.save_map(m)
    text, meta = engine.rehydration_text(store, Config(backend="local", rehydrate_budget=600),
                                         query="idempotency")
    assert meta["backend"] == "local" and "Fix idempotency keys" in text
    rtext, rmeta = recall(store, "duplicate charges", 800, backend=make_backend("local"))
    assert "Fix idempotency keys" in rtext and rmeta["ranking"] == "bm25"
    assert rmeta["backend"] == "local"


class _EP:
    def __init__(self, name, target):
        self.name, self._target = name, target

    def load(self):
        if isinstance(self._target, Exception):
            raise self._target
        return self._target


class _Ranked(LocalBackend):
    def __init__(self, name, priority, **options):
        self.name, self.priority, self.options = name, priority, options


def _install(monkeypatch, *eps):
    import ctxmage.backends as b
    monkeypatch.setattr(b, "registered", lambda: {ep.name: ep for ep in eps})


def test_auto_without_registered_backends_is_local(monkeypatch):
    _install(monkeypatch)
    assert make_backend("auto").name == "local"


def test_auto_picks_highest_priority_and_skips_broken(monkeypatch):
    _install(monkeypatch,
             _EP("low", lambda **o: _Ranked("low", 1, **o)),
             _EP("high", lambda **o: _Ranked("high", 5, **o)),
             _EP("broken", ImportError("missing dependency")),
             _EP("wrong", lambda **o: object()))
    b = make_backend("auto", selector="s")
    assert b.name == "high" and b.options == {"selector": "s"}
    assert make_backend("low").name == "low"
    with pytest.raises(ImportError):
        make_backend("broken")
    with pytest.raises(TypeError):
        make_backend("wrong")


def test_registered_reads_the_entry_point_group(monkeypatch):
    import importlib.metadata as md
    from ctxmage.backends import GROUP, registered
    seen = {}

    def fake(group):
        seen["group"] = group
        return [_EP("mine", None), _EP("local", None)]   # built-in names can't be taken
    monkeypatch.setattr(md, "entry_points", fake)
    assert list(registered()) == ["mine"] and seen["group"] == GROUP == "ctxmage.backends"


def test_unknown_backends():
    for name in ("hosted", "nope"):
        with pytest.raises(KeyError):
            make_backend(name)


def test_shell_imports_with_the_standard_library_only():
    code = (
        "import sys\n"
        "class Block:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.split('.')[0] in ('anthropic', 'openai', 'numpy'):\n"
        "            raise ImportError('blocked ' + name)\n"
        "sys.meta_path.insert(0, Block())\n"
        "import ctxmage.engine, ctxmage.hooks, ctxmage.cli, ctxmage.recall, ctxmage.savings\n"
        "from ctxmage.backends import make_backend\n"
        "print(make_backend('auto').name)\n")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "local"

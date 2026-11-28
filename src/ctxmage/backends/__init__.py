"""Retrieval backends. See base.py for the contract.

- `local`: built in, standard library only. Lexical selection plus one link hop, BM25 recall.
- Any backend another package registers in the `ctxmage.backends` entry-point group, e.g.

      [project.entry-points."ctxmage.backends"]
      mybackend = "my_package.backend:MyBackend"

  The entry point loads a callable (usually the class) that takes keyword options
  (the config file's keys that ctxmage itself doesn't use) and returns a `Backend`. It should
  ignore options it doesn't use.
- `auto` (default): the registered backend with the highest `priority` that loads, else
  `local`. A backend that fails to load is skipped, so a broken optional install never
  breaks a session.
"""

from __future__ import annotations

from .base import Backend, Selection
from .local import LocalBackend

GROUP = "ctxmage.backends"
BUILT_IN = ("local", "auto")


def registered() -> dict:
    """name -> entry point, for every installed backend (built-in names can't be overridden)."""
    from importlib.metadata import entry_points
    return {ep.name: ep for ep in entry_points(group=GROUP) if ep.name not in BUILT_IN}


def _load(ep, options: dict) -> Backend:
    backend = ep.load()(**options)
    if not isinstance(backend, Backend):
        raise TypeError(f"backend {ep.name!r} did not return a ctxmage Backend")
    return backend


def make_backend(kind: str = "auto", **options) -> Backend:
    if kind == "local":
        return LocalBackend()
    eps = registered()
    if kind == "auto":
        loaded = []
        for ep in eps.values():
            try:
                loaded.append(_load(ep, options))
            except Exception:   # missing dependency, bad install: try the next one
                continue
        return max(loaded, key=lambda b: b.priority) if loaded else LocalBackend()
    if kind in eps:
        return _load(eps[kind], options)
    known = " | ".join(["local", "auto", *sorted(eps)])
    raise KeyError(f"unknown backend {kind!r} ({known})")


def backend_for(cfg) -> Backend:
    return make_backend(cfg.backend, **cfg.extra)


__all__ = ["Backend", "GROUP", "LocalBackend", "Selection", "backend_for", "make_backend", "registered"]

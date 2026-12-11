"""ctxmage: a live context map of a Claude Code or Codex session, used to save tokens."""
__version__ = "0.2.0"

EDITION_GROUP = "ctxmage.edition"


def edition() -> tuple[str, str]:
    """(name, version) of the installed edition. An add-on package can register an entry point in
    the "ctxmage.edition" group whose value is the edition's display name; it then reports under
    that name with its own package version. The command stays `ctxmage` either way."""
    try:
        from importlib.metadata import entry_points
        for ep in sorted(entry_points(group=EDITION_GROUP), key=lambda e: e.name):
            name = ep.load()
            if isinstance(name, str) and name.strip():
                return name.strip(), (ep.dist.version if ep.dist else __version__)
    except Exception:
        pass
    return "ctxmage", __version__

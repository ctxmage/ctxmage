"""Management CLI protocol double, used only by scripts/install_smoke.py."""
import json
import os
from pathlib import Path
import shutil
import sys

args = sys.argv[1:]
home = Path(os.environ["CLAUDE_CONFIG_DIR"])
state = home / "fake-marketplaces.json"
with Path(os.environ["CTXMAGE_SMOKE_CLAUDE_LOG"]).open("a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
if args == ["plugin", "marketplace", "list", "--json"]:
    print(state.read_text() if state.exists() else "[]")
elif args == ["plugin", "marketplace", "add", "ctxmage/ctxmage"]:
    target = home / "plugins/marketplaces/ctxmage"
    shutil.copytree(os.environ["CTXMAGE_SMOKE_SOURCE"], target)
    state.write_text('[{"name":"ctxmage"}]')
elif args == ["plugin", "install", "ctxmage@ctxmage", "--scope", "user"]:
    (home / "fake-installed").touch()
elif args == ["plugin", "uninstall", "ctxmage@ctxmage", "--scope", "user"]:
    (home / "fake-installed").unlink()
else:
    sys.exit(f"Unsupported fake Claude invocation: {args}")

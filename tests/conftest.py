"""Never use the developer's agent homes, credentials or telemetry state in tests."""
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolated_user(tmp_path, tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("isolated-home")
    for key, path in {
        "HOME": home, "USERPROFILE": home,
        "LOCALAPPDATA": home / "AppData/Local", "APPDATA": home / "AppData/Roaming",
        "XDG_CONFIG_HOME": home / ".config", "XDG_DATA_HOME": home / ".local/share",
        "XDG_CACHE_HOME": home / ".cache", "CODEX_HOME": home / ".codex",
        "CLAUDE_CONFIG_DIR": home / ".claude", "CLAUDE_PROJECT_DIR": tmp_path / "project",
        "CTXMAGE_HOME": home / "runtime", "CTXMAGE_CONFIG_DIR": home / "ctxmage-config",
        "CTXMAGE_ENV_FILE": home / "absent-env",
    }.items():
        monkeypatch.setenv(key, str(path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    # CI suppression keeps production defaults unchanged, and prevents test reporting.
    monkeypatch.setenv("CI", "1")
    for key in ("CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS",
                "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                "ANTHROPIC_AUTH_TOKEN", "AWS_PROFILE", "AWS_ACCESS_KEY_ID",
                "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(key, raising=False)

"""Release lookup: the wheel is installed only when it matches the release's SHA256SUMS."""
import hashlib
import json
from pathlib import Path
from urllib.error import HTTPError

import pytest

from ctxmage import release

ROOT = Path(__file__).resolve().parents[1]
WHEEL = b"PK\x03\x04 pretend wheel"


def _github(monkeypatch, releases: dict, files: dict):
    def get(url, accept="application/vnd.github+json"):
        if url in files:
            return files[url]
        tag = url.rsplit("/", 1)[-1]
        if url.endswith("/latest") and "latest" in releases:
            return json.dumps(releases["latest"]).encode()
        if tag in releases:
            return json.dumps(releases[tag]).encode()
        raise HTTPError(url, 404, "Not Found", None, None)
    monkeypatch.setattr(release, "_get", get)


def _release(tag, sums_line=None):
    assets = [{"name": "ctxmage-0.3.0-py3-none-any.whl", "browser_download_url": "https://dl/whl"},
              {"name": "ctxmage-0.3.0.tar.gz", "browser_download_url": "https://dl/sdist"}]
    if sums_line is not None:
        assets.append({"name": "SHA256SUMS", "browser_download_url": "https://dl/sums"})
    return {"tag_name": tag, "assets": assets}


def test_matching_wheel_is_installed(monkeypatch, tmp_path):
    monkeypatch.delenv("CTXMAGE_SOURCE", raising=False)
    line = f"{hashlib.sha256(WHEEL).hexdigest()}  ctxmage-0.3.0-py3-none-any.whl\nabc  ctxmage-0.3.0.tar.gz\n"
    _github(monkeypatch, {"latest": _release("v0.3.0", line)}, {"https://dl/sums": line.encode(), "https://dl/whl": WHEEL})
    source, note = release.fetch_source(None, tmp_path)
    assert Path(source).read_bytes() == WHEEL and "matches SHA256SUMS" in note and "v0.3.0" in note


def test_mismatched_wheel_is_refused(monkeypatch, tmp_path):
    monkeypatch.delenv("CTXMAGE_SOURCE", raising=False)
    line = "0" * 64 + "  ctxmage-0.3.0-py3-none-any.whl\n"
    _github(monkeypatch, {"latest": _release("v0.3.0", line)}, {"https://dl/sums": line.encode(), "https://dl/whl": WHEEL})
    with pytest.raises(RuntimeError, match="does not match"):
        release.fetch_source(None, tmp_path)
    assert not list(tmp_path.iterdir())


def test_pinned_version_unchecked_release_and_no_release(monkeypatch, tmp_path):
    monkeypatch.delenv("CTXMAGE_SOURCE", raising=False)
    _github(monkeypatch, {"v0.2.0": _release("v0.2.0")}, {})
    source, note = release.fetch_source("0.2.0", tmp_path)              # 0.2.0 -> v0.2.0
    assert source.endswith("/archive/refs/tags/v0.2.0.zip") and "not checked" in note
    with pytest.raises(RuntimeError, match="v9.9.9"):
        release.fetch_source("v9.9.9", tmp_path)                        # a missing pin is an error
    source, note = release.fetch_source(None, tmp_path)                 # no release at all
    assert source.endswith("/archive/refs/heads/main.zip") and "not checked" in note


def test_offline_and_override(monkeypatch, tmp_path):
    monkeypatch.delenv("CTXMAGE_SOURCE", raising=False)
    monkeypatch.setattr(release, "_get", lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    with pytest.raises(RuntimeError, match="offline"):
        release.fetch_source(None, tmp_path)
    monkeypatch.setenv("CTXMAGE_SOURCE", "/my/checkout")
    assert release.fetch_source(None, tmp_path) == ("/my/checkout", "installing from CTXMAGE_SOURCE=/my/checkout (not checked)")


def test_install_py_carries_the_same_release_code():
    begin, end = "# --- release lookup: copied verbatim into install.py ---", "# --- end of release lookup ---"
    block = lambda text: text[text.index(begin):text.index(end)]
    assert block((ROOT / "install.py").read_text(encoding="utf-8")) == \
        block((ROOT / "src/ctxmage/release.py").read_text(encoding="utf-8"))

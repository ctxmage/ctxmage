"""Find a ctxmage release on GitHub and fetch its wheel, checked against the release's SHA256SUMS.

Used by `ctxmage update`. install.py carries a verbatim copy of the block between the markers,
because it has to run before ctxmage is installed; tests/test_update.py keeps the two identical.
Standard library only.

Each release (built by .github/workflows/release.yml from a v* tag) has a wheel, an sdist and
SHA256SUMS listing both, plus a GitHub build-provenance attestation for each file
(`gh attestation verify <file> --repo ctxmage/ctxmage`). Installing the wheel runs no build code.
The checksums catch a damaged or swapped download; the attestation shows the files were built by
this repository's workflow from the tagged commit.
"""

# --- release lookup: copied verbatim into install.py ---
import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

REPO = "ctxmage/ctxmage"
API = f"https://api.github.com/repos/{REPO}"


def _get(url: str, accept: str = "application/vnd.github+json") -> bytes:
    request = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "ctxmage-installer"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def find_release(version: str | None = None) -> dict | None:
    """The release for `version` (v0.3.0 or 0.3.0), or the latest one; None when the repository has
    no release yet. Raises RuntimeError when GitHub can't be asked or `version` doesn't exist."""
    tag = None if not version else (version if version.startswith("v") else "v" + version)
    url = f"{API}/releases/tags/{tag}" if tag else f"{API}/releases/latest"
    try:
        release = json.loads(_get(url))
    except urllib.error.HTTPError as error:
        if error.code == 404 and not tag:
            return None
        raise RuntimeError(f"could not find ctxmage release {tag or 'latest'}: {error}") from error
    except (OSError, ValueError) as error:
        raise RuntimeError(f"could not look up the ctxmage release: {error}") from error
    if not isinstance(release, dict) or not isinstance(release.get("tag_name"), str):
        raise RuntimeError("unexpected release data from GitHub")
    return release


def fetch_source(version: str | None, workdir: Path) -> tuple[str, str]:
    """(what pip installs, a line saying what it is). CTXMAGE_SOURCE wins; then the release's
    wheel, checked against its SHA256SUMS; a release without them gets its tag archive, unchecked;
    no release at all gets main, unchecked."""
    if os.environ.get("CTXMAGE_SOURCE"):
        source = os.environ["CTXMAGE_SOURCE"]
        return source, f"installing from CTXMAGE_SOURCE={source} (not checked)"
    release = find_release(version)
    if release is None:
        return (f"https://github.com/{REPO}/archive/refs/heads/main.zip",
                "no ctxmage release yet: installing main (not checked)")
    tag = release["tag_name"]
    assets = {a.get("name"): a.get("browser_download_url") for a in release.get("assets") or []
              if isinstance(a, dict)}
    wheels = [n for n in assets if isinstance(n, str) and re.fullmatch(r"ctxmage-[^-]+-py3-none-any\.whl", n)]
    if not wheels or "SHA256SUMS" not in assets:
        return (f"https://github.com/{REPO}/archive/refs/tags/{tag}.zip",
                f"release {tag} has no checksummed wheel: installing its source archive (not checked)")
    name = wheels[0]
    try:
        sums = _get(assets["SHA256SUMS"], "application/octet-stream").decode("utf-8")
        data = _get(assets[name], "application/octet-stream")
    except (OSError, UnicodeDecodeError) as error:
        raise RuntimeError(f"could not download ctxmage {tag}: {error}") from error
    expected = next((line.split()[0].lower() for line in sums.splitlines()
                     if line.split()[1:] and line.split()[-1].lstrip("*") == name), None)
    actual = hashlib.sha256(data).hexdigest()
    if expected != actual:
        raise RuntimeError(f"{name} does not match the SHA256SUMS of release {tag}; not installing it")
    workdir.mkdir(parents=True, exist_ok=True)
    wheel = workdir / name
    wheel.write_bytes(data)
    return str(wheel), f"installing ctxmage {tag} ({name}, sha256 {actual[:12]}… matches SHA256SUMS)"
# --- end of release lookup ---

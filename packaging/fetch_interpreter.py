"""
Downloads and verifies the compatible antlr-impl interpreter JAR from GitHub Releases.

    python packaging/fetch_interpreter.py
    python packaging/fetch_interpreter.py --repo atom7xyz/antlr-impl --major 1 --output jar/interpreter.jar
    python packaging/fetch_interpreter.py --tag 1.2.0 --output resources/antlr_lexers/interpreter.jar

By default it resolves the highest stable release matching --major (excluding drafts and
pre-releases), verifies SHA-256 integrity (against GitHub's asset digest and any published
.sha256 sidecar file), checks ZIP integrity and required bridge/parser classes, and writes
the output file atomically.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from typing import Optional

DEFAULT_REPO = "atom7xyz/antlr-impl"
DEFAULT_MAJOR = 1
DEFAULT_OUTPUT = os.path.join("resources", "antlr_lexers", "interpreter.jar")
API_BASE = "https://api.github.com"

JAR_NAME_PATTERN = re.compile(r"^antlr-impl-.*\.jar$")
SEMVER_STABLE_PATTERN = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
SHA256_HEX_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")
NEXT_LINK_PATTERN = re.compile(r'<([^>]+)>;\s*rel="next"')

REQUIRED_CLASSES = (
    "xyz/atom7/bridge/DebugSession.class",
    "xyz/atom7/bridge/StateUpdate.class",
    "xyz/atom7/bridge/StateDelta.class",
    "xyz/atom7/parser/ijvm/IJVMParserHelper.class",
    "xyz/atom7/parser/asm8088/ASM8088ParserHelper.class",
)

RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_PAGES = 20


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strips Authorization when redirecting to a different host (e.g. GitHub -> Azure Blob)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None
        old_host = urllib.parse.urlsplit(req.full_url).netloc.lower()
        new_host = urllib.parse.urlsplit(redirected.full_url).netloc.lower()
        if old_host != new_host:
            for hdr_map in (redirected.headers, redirected.unredirected_hdrs):
                for key in list(hdr_map.keys()):
                    if key.lower() == "authorization":
                        del hdr_map[key]
        return redirected


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_SafeRedirectHandler())


def _auth_token() -> str:
    return (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()


def _make_request(url: str, accept: str, token: str) -> urllib.request.Request:
    headers = {
        "Accept": accept,
        "User-Agent": "Assembly-UI-fetch-interpreter",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return urllib.request.Request(url, headers=headers)


def _retry_delay(attempt: int, exc: Exception) -> float:
    if isinstance(exc, urllib.error.HTTPError) and exc.headers:
        retry_after = exc.headers.get("Retry-After")
        if retry_after and retry_after.isdigit():
            return min(float(int(retry_after)), 30.0)
    return float(2 ** attempt)


def _open_with_retries(
    opener: urllib.request.OpenerDirector,
    url: str,
    accept: str,
    token: str,
    timeout: int = 30,
    attempts: int = 4,
):
    last_error: Optional[Exception] = None
    for attempt in range(1, attempts + 1):
        req = _make_request(url, accept=accept, token=token)
        try:
            return opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            body_preview = ""
            try:
                raw = exc.read(512).decode("utf-8", errors="replace").strip()
                if raw:
                    try:
                        body_preview = json.loads(raw).get("message", raw)
                    except ValueError:
                        body_preview = raw
            except OSError:
                pass
            if exc.code in RETRYABLE_STATUSES and attempt < attempts:
                delay = _retry_delay(attempt, exc)
                print(
                    f"Retrying {url} after HTTP {exc.code} in {delay:.0f}s (attempt {attempt}/{attempts})...",
                    file=sys.stderr,
                )
                time.sleep(delay)
                last_error = exc
                continue
            detail = f": {body_preview}" if body_preview else ""
            raise RuntimeError(f"HTTP {exc.code} fetching {url}{detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < attempts:
                delay = _retry_delay(attempt, exc)
                print(
                    f"Retrying {url} after network error ({exc}) in {delay:.0f}s (attempt {attempt}/{attempts})...",
                    file=sys.stderr,
                )
                time.sleep(delay)
                last_error = exc
                continue
            raise RuntimeError(f"Network error fetching {url}: {exc}") from exc
    raise RuntimeError(f"Failed fetching {url}: {last_error}")


def _fetch_json(opener: urllib.request.OpenerDirector, url: str, token: str):
    with _open_with_retries(opener, url, accept="application/vnd.github+json", token=token) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        link = resp.headers.get("Link", "")
        return data, link


def _next_link(link_header: str) -> Optional[str]:
    match = NEXT_LINK_PATTERN.search(link_header or "")
    return match.group(1) if match else None


def fetch_release_by_tag(opener: urllib.request.OpenerDirector, repo: str, tag: str, token: str) -> dict:
    encoded = urllib.parse.quote(tag, safe="")
    url = f"{API_BASE}/repos/{repo}/releases/tags/{encoded}"
    release, _ = _fetch_json(opener, url, token=token)
    if not isinstance(release, dict):
        raise RuntimeError(f"Unexpected API response for release tag '{tag}' in {repo}")
    return release


def fetch_all_releases(opener: urllib.request.OpenerDirector, repo: str, token: str) -> list[dict]:
    url: Optional[str] = f"{API_BASE}/repos/{repo}/releases?per_page=100"
    releases: list[dict] = []
    pages = 0
    while url and pages < MAX_PAGES:
        page, link = _fetch_json(opener, url, token=token)
        if not isinstance(page, list):
            raise RuntimeError(f"Unexpected releases API response from {repo}")
        releases.extend(page)
        pages += 1
        url = _next_link(link)
    return releases


def parse_stable_semver(tag: str) -> Optional[tuple[int, int, int]]:
    match = SEMVER_STABLE_PATTERN.match(tag.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def select_compatible_release(releases: list[dict], major: int) -> dict:
    candidates: list[tuple[tuple[int, int, int], str, dict]] = []
    for release in releases:
        if release.get("draft") or release.get("prerelease"):
            continue
        tag = str(release.get("tag_name") or "")
        version = parse_stable_semver(tag)
        if version is None or version[0] != major:
            continue
        published_at = str(release.get("published_at") or release.get("created_at") or "")
        candidates.append((version, published_at, release))

    if not candidates:
        raise RuntimeError(f"No stable {major}.x release found")

    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[-1][2]


def select_jar_asset(release: dict) -> dict:
    assets = release.get("assets") or []
    matches = [a for a in assets if JAR_NAME_PATTERN.match(str(a.get("name") or ""))]
    tag = release.get("tag_name", "<unknown>")
    if len(matches) != 1:
        names = [str(a.get("name")) for a in assets]
        raise RuntimeError(
            f"Expected exactly one antlr-impl-*.jar asset in release {tag}, "
            f"found {len(matches)} (all assets: {names})"
        )
    return matches[0]


def find_checksum_asset(release: dict, jar_name: str) -> Optional[dict]:
    assets = release.get("assets") or []
    preferred = (f"{jar_name}.sha256", "SHA256SUMS", "SHA256SUMS.txt")
    by_name = {str(a.get("name") or ""): a for a in assets}
    for name in preferred:
        if name in by_name:
            return by_name[name]
    return None


def parse_asset_digest(asset: dict) -> Optional[str]:
    digest = asset.get("digest")
    if not isinstance(digest, str) or not digest.startswith("sha256:"):
        return None
    hex_value = digest.split(":", 1)[1].strip()
    if not SHA256_HEX_PATTERN.match(hex_value):
        raise RuntimeError(f"Malformed GitHub asset digest for {asset.get('name')}: {digest!r}")
    return hex_value.lower()


def parse_checksum_text(text: str, jar_name: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    if len(lines) == 1 and SHA256_HEX_PATTERN.match(lines[0]):
        return lines[0].lower()

    for line in lines:
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, filename = parts[0], parts[1].lstrip("*").strip()
        if SHA256_HEX_PATTERN.match(digest) and os.path.basename(filename) == jar_name:
            return digest.lower()

    raise RuntimeError(f"No valid SHA-256 entry for {jar_name} in checksum file")


def _asset_download_url(asset: dict) -> tuple[str, str]:
    api_url = asset.get("url")
    if api_url:
        return str(api_url), "application/octet-stream"
    browser_url = asset.get("browser_download_url")
    if browser_url:
        return str(browser_url), "application/octet-stream"
    raise RuntimeError(f"Asset {asset.get('name')} has no download URL")


def _download_asset_bytes(opener: urllib.request.OpenerDirector, asset: dict, token: str) -> bytes:
    url, accept = _asset_download_url(asset)
    with _open_with_retries(opener, url, accept=accept, token=token, timeout=60) as resp:
        return resp.read()


def _download_asset_to_file(
    opener: urllib.request.OpenerDirector, asset: dict, dest_path: str, token: str
) -> tuple[int, str]:
    url, accept = _asset_download_url(asset)
    hasher = hashlib.sha256()
    total_bytes = 0
    with _open_with_retries(opener, url, accept=accept, token=token, timeout=120) as resp:
        with open(dest_path, "wb") as out:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                out.write(chunk)
                hasher.update(chunk)
                total_bytes += len(chunk)
    return total_bytes, hasher.hexdigest()


def verify_jar_structure(jar_path: str) -> None:
    try:
        with zipfile.ZipFile(jar_path, "r") as zf:
            corrupt = zf.testzip()
            if corrupt is not None:
                raise RuntimeError(f"Corrupt JAR entry: {corrupt}")
            entries = set(zf.namelist())
    except zipfile.BadZipFile as exc:
        raise RuntimeError(f"Downloaded file is not a valid JAR/ZIP archive: {exc}") from exc

    missing = [cls for cls in REQUIRED_CLASSES if cls not in entries]
    if missing:
        raise RuntimeError(f"Downloaded JAR is missing required classes: {', '.join(missing)}")


def fetch_and_verify(
    repo: str,
    major: int,
    output: str,
    tag: str = "",
    require_checksum: bool = True,
    opener: Optional[urllib.request.OpenerDirector] = None,
) -> dict[str, str]:
    token = _auth_token()
    client = opener or _build_opener()

    requested = tag.strip()
    if requested:
        release = fetch_release_by_tag(client, repo, requested, token=token)
    else:
        releases = fetch_all_releases(client, repo, token=token)
        release = select_compatible_release(releases, major=major)

    resolved_tag = str(release["tag_name"])
    jar_asset = select_jar_asset(release)
    jar_name = str(jar_asset["name"])

    expected_digests: list[tuple[str, str]] = []
    api_digest = parse_asset_digest(jar_asset)
    if api_digest:
        expected_digests.append(("GitHub release asset digest", api_digest))

    checksum_asset = find_checksum_asset(release, jar_name)
    if checksum_asset is not None:
        checksum_text = _download_asset_bytes(client, checksum_asset, token=token).decode("utf-8")
        expected_digests.append((str(checksum_asset["name"]), parse_checksum_text(checksum_text, jar_name)))

    if require_checksum and not expected_digests:
        raise RuntimeError(
            f"No SHA-256 digest or checksum asset available for {jar_name} in {repo} {resolved_tag}"
        )

    output_abs = os.path.abspath(output)
    parent_dir = os.path.dirname(output_abs)
    os.makedirs(parent_dir, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(prefix=".interpreter-", suffix=".jar.tmp", dir=parent_dir)
    os.close(fd)
    try:
        size, actual_sha256 = _download_asset_to_file(client, jar_asset, tmp_path, token=token)

        expected_size = jar_asset.get("size")
        if isinstance(expected_size, int) and size != expected_size:
            raise RuntimeError(f"Size mismatch for {jar_name}: downloaded {size} bytes, expected {expected_size}")

        for source_name, expected_hex in expected_digests:
            if actual_sha256 != expected_hex:
                raise RuntimeError(
                    f"SHA-256 mismatch for {jar_name} against {source_name}: "
                    f"got {actual_sha256}, expected {expected_hex}"
                )

        verify_jar_structure(tmp_path)
        os.replace(tmp_path, output_abs)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise

    verified_by = ", ".join(name for name, _ in expected_digests) or "unverified"
    print(
        f"Fetched {repo} {resolved_tag} ({jar_name}, {size} bytes, "
        f"sha256:{actual_sha256}, verified by: {verified_by}) -> {output}"
    )
    return {"version": resolved_tag, "asset": jar_name, "sha256": actual_sha256}


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Download and verify the compatible antlr-impl interpreter JAR.")
    parser.add_argument("--repo", default=DEFAULT_REPO, help=f"GitHub repository (default: {DEFAULT_REPO})")
    parser.add_argument(
        "--major",
        type=int,
        default=DEFAULT_MAJOR,
        help=f"Compatible major version series when --tag is empty (default: {DEFAULT_MAJOR})",
    )
    parser.add_argument("--tag", default="", help="Specific release tag to fetch; empty resolves latest compatible")
    parser.add_argument("--output", default=DEFAULT_OUTPUT, help=f"Destination JAR path (default: {DEFAULT_OUTPUT})")
    parser.add_argument("--github-output", default="", help="Optional path to GitHub Actions $GITHUB_OUTPUT file")
    parser.add_argument(
        "--allow-unverified",
        action="store_true",
        help="Allow download even if neither a GitHub asset digest nor a .sha256 asset is present",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        result = fetch_and_verify(
            repo=args.repo,
            major=args.major,
            output=args.output,
            tag=args.tag,
            require_checksum=not args.allow_unverified,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as gh_out:
            gh_out.write(f"version={result['version']}\n")
            gh_out.write(f"asset={result['asset']}\n")
            gh_out.write(f"sha256={result['sha256']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

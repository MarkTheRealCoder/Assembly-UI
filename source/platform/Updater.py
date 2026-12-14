"""
Cross-platform update checker and installer for Assembly Stdio and its antlr-impl interpreter.

Pure Python (no Qt widget dependency) with progress, logging, and cancellation hooks so the
Update dialog can drive it on a background QThread and unit tests can exercise it directly.
"""
from __future__ import annotations

import ctypes
import datetime
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from typing import Callable, Optional

from source.platform.AppInfo import (
    AppInfo,
    current_platform_target,
    parse_stable_semver,
    read_jar_pom_version,
)

API_BASE = "https://api.github.com"
JAR_NAME_PATTERN = re.compile(r"^antlr-impl-.*\.jar$")
SHA256_HEX_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")
NEXT_LINK_PATTERN = re.compile(r'<([^>]+)>;\s*rel="next"')

REQUIRED_INTERPRETER_CLASSES = (
    "xyz/atom7/bridge/DebugSession.class",
    "xyz/atom7/bridge/StateUpdate.class",
    "xyz/atom7/bridge/StateDelta.class",
    "xyz/atom7/parser/ijvm/IJVMParserHelper.class",
    "xyz/atom7/parser/asm8088/ASM8088ParserHelper.class",
)

PLATFORM_ASSETS = {
    "windows-x64": "AssemblyStdio-windows-x64.zip",
    "linux-x64": "AssemblyStdio-linux-x64.tar.gz",
    "macos-arm64": "AssemblyStdio-macos-arm64.pkg",
    "macos-x64": "AssemblyStdio-macos-x64.pkg",
}

RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_PAGES = 10

LogCallback = Callable[[str], None]
ProgressCallback = Callable[[int, int, str], None]


class UpdateCancelled(Exception):
    """Raised when the user cancels an in-progress check or download."""


@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    url: str
    size: int
    digest_sha256: Optional[str]


@dataclass(frozen=True)
class UpdateCheckResult:
    kind: str  # "app", "interpreter", "app_manual", "up_to_date"
    summary: str
    current_app_version: str
    latest_app_version: Optional[str]
    app_release_url: str
    app_release_notes: str
    app_asset: Optional[ReleaseAsset]
    app_checksum_asset: Optional[ReleaseAsset]
    current_interpreter_version: str
    latest_interpreter_version: Optional[str]
    interpreter_release_url: str
    interpreter_asset: Optional[ReleaseAsset]
    interpreter_checksum_asset: Optional[ReleaseAsset]
    target: Optional[str]


@dataclass
class InstallResult:
    kind: str  # "app", "interpreter", "manual"
    summary: str
    needs_restart: bool = False
    apply_command: list[str] = field(default_factory=list)
    apply_needs_elevation: bool = False
    apply_elevated_args: str = ""
    relaunch_command: list[str] = field(default_factory=list)
    updated_jar_path: Optional[str] = None
    updated_jar_version: Optional[str] = None
    manual_artifact_path: Optional[str] = None
    manual_command: Optional[str] = None


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strips Authorization when redirecting across hosts (e.g. GitHub API -> objects.githubusercontent.com)."""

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


def _timestamp(message: str) -> str:
    now = datetime.datetime.now().strftime("%H:%M:%S")
    return f"[{now}] {message}"


def _emit_log(log: Optional[LogCallback], message: str) -> None:
    if log is not None:
        log(_timestamp(message))


def _emit_progress(progress: Optional[ProgressCallback], current: int, total: int, phase: str) -> None:
    if progress is not None:
        progress(current, total, phase)


def _check_cancelled(cancel_event: Optional[threading.Event]) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise UpdateCancelled("Update cancelled by user.")


def _sleep_cancellable(seconds: float, cancel_event: Optional[threading.Event]) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        _check_cancelled(cancel_event)
        time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))


def _make_request(url: str, accept: str, token: str) -> urllib.request.Request:
    headers = {
        "Accept": accept,
        "User-Agent": "Assembly-Stdio-Updater",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return urllib.request.Request(url, headers=headers)


def _open_with_retries(
    opener: urllib.request.OpenerDirector,
    url: str,
    *,
    accept: str,
    token: str,
    timeout: int = 30,
    attempts: int = 3,
    log: Optional[LogCallback] = None,
    cancel_event: Optional[threading.Event] = None,
):
    last_error: Optional[Exception] = None
    for attempt in range(1, attempts + 1):
        _check_cancelled(cancel_event)
        req = _make_request(url, accept=accept, token=token)
        try:
            return opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                raw = exc.read(512).decode("utf-8", errors="replace").strip()
                if raw:
                    try:
                        detail = json.loads(raw).get("message", raw)
                    except ValueError:
                        detail = raw
            except OSError:
                pass
            if exc.code in RETRYABLE_STATUSES and attempt < attempts:
                delay = float(2 ** attempt)
                _emit_log(log, f"HTTP {exc.code}, retrying in {delay:.0f}s (attempt {attempt}/{attempts})...")
                _sleep_cancellable(delay, cancel_event)
                last_error = exc
                continue
            suffix = f": {detail}" if detail else ""
            raise RuntimeError(f"GitHub request failed (HTTP {exc.code}){suffix}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < attempts:
                delay = float(2 ** attempt)
                _emit_log(log, f"Network error ({exc}), retrying in {delay:.0f}s (attempt {attempt}/{attempts})...")
                _sleep_cancellable(delay, cancel_event)
                last_error = exc
                continue
            raise RuntimeError(f"Network error contacting GitHub: {exc}") from exc
    raise RuntimeError(f"Failed contacting GitHub: {last_error}")


def _next_link(link_header: str) -> Optional[str]:
    match = NEXT_LINK_PATTERN.search(link_header or "")
    return match.group(1) if match else None


def _fetch_releases(
    opener: urllib.request.OpenerDirector,
    repo: str,
    *,
    token: str,
    log: Optional[LogCallback] = None,
    cancel_event: Optional[threading.Event] = None,
) -> list[dict]:
    url: Optional[str] = f"{API_BASE}/repos/{repo}/releases?per_page=100"
    releases: list[dict] = []
    pages = 0
    while url and pages < MAX_PAGES:
        with _open_with_retries(
            opener, url, accept="application/vnd.github+json", token=token, log=log, cancel_event=cancel_event
        ) as resp:
            page = json.loads(resp.read().decode("utf-8"))
            link = resp.headers.get("Link", "")
        if not isinstance(page, list):
            raise RuntimeError(f"Unexpected releases API payload from {repo}")
        releases.extend(page)
        pages += 1
        url = _next_link(link)
    return releases


def _parse_asset_digest(asset: dict) -> Optional[str]:
    digest = asset.get("digest")
    if not isinstance(digest, str) or not digest.startswith("sha256:"):
        return None
    hex_val = digest.split(":", 1)[1].strip()
    if not SHA256_HEX_PATTERN.match(hex_val):
        return None
    return hex_val.lower()


def _to_release_asset(asset: dict) -> ReleaseAsset:
    download_url = str(asset.get("url") or asset.get("browser_download_url") or "")
    return ReleaseAsset(
        name=str(asset.get("name") or ""),
        url=download_url,
        size=int(asset.get("size") or 0),
        digest_sha256=_parse_asset_digest(asset),
    )


def _find_checksum_asset(assets: list[dict], target_name: str) -> Optional[ReleaseAsset]:
    by_name = {str(a.get("name") or ""): a for a in assets}
    for candidate in (f"{target_name}.sha256", "SHA256SUMS", "SHA256SUMS.txt"):
        if candidate in by_name:
            return _to_release_asset(by_name[candidate])
    return None


def parse_checksum_text(text: str, filename: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    if len(lines) == 1 and SHA256_HEX_PATTERN.match(lines[0]):
        return lines[0].lower()
    for line in lines:
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, fname = parts[0], parts[1].lstrip("*").strip()
        if SHA256_HEX_PATTERN.match(digest) and os.path.basename(fname) == filename:
            return digest.lower()
    raise RuntimeError(f"No valid SHA-256 entry for {filename} in checksum file")


def select_latest_release(releases: list[dict], major: Optional[int] = None) -> Optional[dict]:
    """Select the highest stable non-draft, non-prerelease release, optionally constrained to a major version."""
    candidates: list[tuple[tuple[int, int, int], str, dict]] = []
    for rel in releases:
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = str(rel.get("tag_name") or "")
        sem = parse_stable_semver(tag)
        if sem is None:
            continue
        if major is not None and sem[0] != major:
            continue
        published = str(rel.get("published_at") or rel.get("created_at") or "")
        candidates.append((sem, published, rel))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[-1][2]


def _format_mb(byte_count: int) -> str:
    return f"{byte_count / (1024 * 1024):.1f} MB"


def _download_asset_bytes(
    opener: urllib.request.OpenerDirector,
    asset: ReleaseAsset,
    *,
    token: str,
    log: Optional[LogCallback] = None,
    cancel_event: Optional[threading.Event] = None,
) -> bytes:
    with _open_with_retries(
        opener, asset.url, accept="application/octet-stream", token=token, timeout=60, log=log, cancel_event=cancel_event
    ) as resp:
        return resp.read()


def _download_and_verify_asset(
    opener: urllib.request.OpenerDirector,
    asset: ReleaseAsset,
    checksum_asset: Optional[ReleaseAsset],
    dest_path: str,
    *,
    token: str,
    log: Optional[LogCallback] = None,
    progress: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
) -> str:
    """Download an asset with live progress reporting and verify byte size + SHA-256."""
    expected_digests: list[tuple[str, str]] = []
    if asset.digest_sha256:
        expected_digests.append(("GitHub asset digest", asset.digest_sha256))
    if checksum_asset is not None:
        _emit_log(log, f"Downloading checksum file {checksum_asset.name}...")
        raw = _download_asset_bytes(opener, checksum_asset, token=token, log=log, cancel_event=cancel_event)
        expected_digests.append((checksum_asset.name, parse_checksum_text(raw.decode("utf-8"), asset.name)))

    if not expected_digests:
        raise RuntimeError(f"Refusing to install {asset.name}: no SHA-256 checksum is published for this asset.")

    size_label = f" ({_format_mb(asset.size)})" if asset.size > 0 else ""
    _emit_log(log, f"Downloading {asset.name}{size_label}...")
    _emit_progress(progress, 0, asset.size, f"Downloading {asset.name}...")

    hasher = hashlib.sha256()
    downloaded = 0
    last_emit = 0.0

    with _open_with_retries(
        opener, asset.url, accept="application/octet-stream", token=token, timeout=120, log=log, cancel_event=cancel_event
    ) as resp:
        total = asset.size
        if total <= 0:
            content_len = resp.headers.get("Content-Length")
            if content_len and content_len.isdigit():
                total = int(content_len)
        with open(dest_path, "wb") as out:
            while True:
                _check_cancelled(cancel_event)
                chunk = resp.read(65536)
                if not chunk:
                    break
                out.write(chunk)
                hasher.update(chunk)
                downloaded += len(chunk)
                now = time.monotonic()
                if now - last_emit >= 0.1 or (total > 0 and downloaded >= total):
                    phase = (
                        f"Downloading {asset.name} ({_format_mb(downloaded)} / {_format_mb(total)})"
                        if total > 0
                        else f"Downloading {asset.name} ({_format_mb(downloaded)})"
                    )
                    _emit_progress(progress, downloaded, total, phase)
                    last_emit = now

    if asset.size > 0 and downloaded != asset.size:
        raise RuntimeError(f"Download size mismatch for {asset.name}: got {downloaded} bytes, expected {asset.size}")

    actual_sha256 = hasher.hexdigest()
    _emit_progress(progress, 0, 0, f"Verifying SHA-256 of {asset.name}...")
    for source_name, expected in expected_digests:
        if actual_sha256 != expected:
            raise RuntimeError(
                f"SHA-256 mismatch for {asset.name} ({source_name}): got {actual_sha256}, expected {expected}"
            )
        _emit_log(log, f"Verified SHA-256 ({source_name}): {actual_sha256}")

    return actual_sha256


def verify_interpreter_jar(jar_path: str) -> str:
    """Verify ZIP CRC integrity and required bridge/parser classes; return embedded version (if any)."""
    try:
        with zipfile.ZipFile(jar_path, "r") as zf:
            corrupt = zf.testzip()
            if corrupt is not None:
                raise RuntimeError(f"Corrupt entry inside downloaded JAR: {corrupt}")
            entries = set(zf.namelist())
    except zipfile.BadZipFile as exc:
        raise RuntimeError(f"Downloaded interpreter is not a valid JAR archive: {exc}") from exc

    missing = [cls for cls in REQUIRED_INTERPRETER_CLASSES if cls not in entries]
    if missing:
        raise RuntimeError(f"Downloaded interpreter JAR is missing required classes: {', '.join(missing)}")
    return read_jar_pom_version(jar_path) or ""


def _ensure_within_directory(base_dir: str, target_path: str) -> None:
    base_real = os.path.realpath(base_dir)
    target_real = os.path.realpath(target_path)
    if os.path.commonpath([base_real, target_real]) != base_real:
        raise RuntimeError(f"Refusing to extract path outside staging directory: {target_path}")


def safe_extract_zip(archive_path: str, dest_dir: str) -> None:
    """Extract a ZIP archive while preventing path traversal and preserving Unix execute bits."""
    os.makedirs(dest_dir, exist_ok=True)
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            member_path = os.path.normpath(os.path.join(dest_dir, info.filename))
            _ensure_within_directory(dest_dir, member_path)
            if info.is_dir():
                os.makedirs(member_path, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(member_path), exist_ok=True)
            with zf.open(info, "r") as src, open(member_path, "wb") as dst:
                shutil.copyfileobj(src, dst)
            unix_mode = (info.external_attr >> 16) & 0o777
            if unix_mode and os.name != "nt":
                os.chmod(member_path, unix_mode)


def safe_extract_tar(archive_path: str, dest_dir: str) -> None:
    """Extract a .tar.gz archive safely, blocking path traversal, escaping symlinks, and device nodes."""
    os.makedirs(dest_dir, exist_ok=True)
    dest_real = os.path.realpath(dest_dir)
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                raise RuntimeError(f"Refusing unsafe special tar entry: {member.name}")
            if os.path.isabs(member.name):
                raise RuntimeError(f"Refusing absolute tar path: {member.name}")

            target_path = os.path.normpath(os.path.join(dest_dir, member.name))
            _ensure_within_directory(dest_dir, target_path)

            if member.isdir():
                os.makedirs(target_path, exist_ok=True)
                continue

            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            if member.issym():
                if os.path.isabs(member.linkname):
                    raise RuntimeError(f"Refusing absolute symlink target: {member.name} -> {member.linkname}")
                resolved_link = os.path.realpath(os.path.join(os.path.dirname(target_path), member.linkname))
                if os.path.commonpath([dest_real, resolved_link]) != dest_real:
                    raise RuntimeError(f"Refusing escaping symlink: {member.name} -> {member.linkname}")
                if os.path.lexists(target_path):
                    os.unlink(target_path)
                os.symlink(member.linkname, target_path)
                continue

            if member.islnk():
                link_target = os.path.normpath(os.path.join(dest_dir, member.linkname))
                _ensure_within_directory(dest_dir, link_target)
                if os.path.lexists(target_path):
                    os.unlink(target_path)
                os.link(link_target, target_path)
                continue

            if member.isfile():
                extracted = tf.extractfile(member)
                if extracted is None:
                    continue
                with extracted, open(target_path, "wb") as dst:
                    shutil.copyfileobj(extracted, dst)
                if member.mode:
                    os.chmod(target_path, stat.S_IMODE(member.mode))


def check_for_updates(
    info: AppInfo,
    *,
    log: Optional[LogCallback] = None,
    progress: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
    opener: Optional[urllib.request.OpenerDirector] = None,
) -> UpdateCheckResult:
    """Check GitHub Releases for both Assembly-UI and compatible antlr-impl updates."""
    token = _auth_token()
    client = opener or _build_opener()
    target = info.build_target if info.build_target in PLATFORM_ASSETS else current_platform_target()

    _emit_progress(progress, 0, 0, "Checking Assembly-UI releases...")
    _emit_log(log, f"Current Assembly Stdio: {info.app_version} (target: {info.build_target})")
    _emit_log(log, f"Current antlr-impl: {info.interpreter_version} [{info.interpreter_source}]")
    if info.interpreter_sha256:
        _emit_log(log, f"Current interpreter SHA-256: {info.interpreter_sha256}")

    _emit_log(log, f"Querying latest releases from {info.app_repo}...")
    app_releases = _fetch_releases(client, info.app_repo, token=token, log=log, cancel_event=cancel_event)
    latest_app_rel = select_latest_release(app_releases)

    latest_app_version: Optional[str] = None
    app_release_url = f"https://github.com/{info.app_repo}/releases"
    app_release_notes = ""
    app_asset: Optional[ReleaseAsset] = None
    app_checksum_asset: Optional[ReleaseAsset] = None

    if latest_app_rel is not None:
        latest_app_version = str(latest_app_rel.get("tag_name") or "").lstrip("v")
        app_release_url = str(latest_app_rel.get("html_url") or app_release_url)
        app_release_notes = str(latest_app_rel.get("body") or "").strip()
        assets = latest_app_rel.get("assets") or []
        expected_asset_name = PLATFORM_ASSETS.get(target or "")
        if expected_asset_name:
            for raw_asset in assets:
                if str(raw_asset.get("name") or "") == expected_asset_name:
                    app_asset = _to_release_asset(raw_asset)
                    app_checksum_asset = _find_checksum_asset(assets, expected_asset_name)
                    break
        _emit_log(log, f"Latest Assembly-UI release: v{latest_app_version}")
    else:
        _emit_log(log, f"No stable releases found in {info.app_repo}.")

    _emit_progress(progress, 0, 0, f"Checking antlr-impl {info.interpreter_major}.x releases...")
    _emit_log(log, f"Querying latest compatible {info.interpreter_major}.x releases from {info.interpreter_repo}...")
    interp_releases = _fetch_releases(client, info.interpreter_repo, token=token, log=log, cancel_event=cancel_event)
    latest_interp_rel = select_latest_release(interp_releases, major=info.interpreter_major)

    latest_interp_version: Optional[str] = None
    interp_release_url = f"https://github.com/{info.interpreter_repo}/releases"
    interp_asset: Optional[ReleaseAsset] = None
    interp_checksum_asset: Optional[ReleaseAsset] = None

    if latest_interp_rel is not None:
        latest_interp_version = str(latest_interp_rel.get("tag_name") or "").lstrip("v")
        interp_release_url = str(latest_interp_rel.get("html_url") or interp_release_url)
        assets = latest_interp_rel.get("assets") or []
        jar_matches = [a for a in assets if JAR_NAME_PATTERN.match(str(a.get("name") or ""))]
        if len(jar_matches) == 1:
            interp_asset = _to_release_asset(jar_matches[0])
            interp_checksum_asset = _find_checksum_asset(assets, interp_asset.name)
        _emit_log(
            log,
            f"Latest compatible antlr-impl {info.interpreter_major}.x release: {latest_interp_version}"
            + (f" (sha256:{interp_asset.digest_sha256[:12]}...)" if interp_asset and interp_asset.digest_sha256 else ""),
        )
    else:
        _emit_log(log, f"No stable {info.interpreter_major}.x releases found in {info.interpreter_repo}.")

    current_app_sem = parse_stable_semver(info.app_version_raw)
    latest_app_sem = parse_stable_semver(latest_app_version or "")
    app_update_available = False
    if latest_app_sem is not None:
        if current_app_sem is None:
            app_update_available = info.is_frozen
        else:
            app_update_available = latest_app_sem > current_app_sem

    current_interp_sem = parse_stable_semver(info.interpreter_version)
    latest_interp_sem = parse_stable_semver(latest_interp_version or "")
    interp_update_available = False
    if latest_interp_sem is not None and interp_asset is not None:
        if current_interp_sem is None:
            interp_update_available = bool(
                interp_asset.digest_sha256 and info.interpreter_sha256 != interp_asset.digest_sha256
            )
        else:
            interp_update_available = latest_interp_sem > current_interp_sem

    if info.is_frozen and app_update_available and app_asset is not None:
        kind = "app"
        summary = f"Assembly Stdio v{latest_app_version} is available ({_format_mb(app_asset.size)})."
        _emit_log(log, f"Update ready: Assembly Stdio {info.app_version} -> v{latest_app_version}")
    elif interp_update_available:
        kind = "interpreter"
        summary = f"Interpreter antlr-impl {latest_interp_version} is available."
        _emit_log(log, f"Update ready: antlr-impl {info.interpreter_version} -> {latest_interp_version}")
        if app_update_available and not info.is_frozen:
            _emit_log(
                log,
                f"Note: Assembly Stdio v{latest_app_version} is also released (pull latest git commits to update source).",
            )
    elif app_update_available:
        kind = "app_manual"
        summary = f"Assembly Stdio v{latest_app_version} is available (manual update)."
        _emit_log(log, f"Assembly Stdio v{latest_app_version} is available at {app_release_url}")
    else:
        kind = "up_to_date"
        summary = "Assembly Stdio and antlr-impl are up to date."
        _emit_log(log, "Everything is already up to date.")

    return UpdateCheckResult(
        kind=kind,
        summary=summary,
        current_app_version=info.app_version,
        latest_app_version=latest_app_version,
        app_release_url=app_release_url,
        app_release_notes=app_release_notes,
        app_asset=app_asset,
        app_checksum_asset=app_checksum_asset,
        current_interpreter_version=info.interpreter_version,
        latest_interpreter_version=latest_interp_version,
        interpreter_release_url=interp_release_url,
        interpreter_asset=interp_asset,
        interpreter_checksum_asset=interp_checksum_asset,
        target=target,
    )


def _is_jvm_running() -> bool:
    jpype_mod = sys.modules.get("jpype")
    if jpype_mod is None:
        return False
    try:
        return bool(jpype_mod.isJVMStarted())
    except Exception:
        return False


def _current_relaunch_command(info: AppInfo) -> list[str]:
    if sys.platform == "darwin" and info.is_frozen:
        # Walk up from .../AssemblyStdio.app/Contents/MacOS/AssemblyStdio to AssemblyStdio.app
        bundle = os.path.normpath(os.path.join(os.path.dirname(info.app_executable), os.pardir, os.pardir))
        if bundle.endswith(".app") and os.path.isdir(bundle):
            return ["/bin/sh", "-c", 'sleep 1; open -n "$1"', "_", bundle]
    if info.is_frozen:
        if os.name == "nt":
            return [info.app_executable]
        return ["/bin/sh", "-c", 'sleep 1; nohup "$1" >/dev/null 2>&1 &', "_", info.app_executable]
    if os.name == "nt":
        return [sys.executable, *sys.argv]
    return ["/bin/sh", "-c", 'sleep 1; exec "$@" >/dev/null 2>&1', "_", sys.executable, *sys.argv]


def _write_linux_apply_script(staging_root: str) -> str:
    script_path = os.path.join(staging_root, "apply_update.sh")
    script = """#!/bin/sh
set -eu
OLD_PID="$1"
INSTALL_DIR="$2"
STAGED_DIR="$3"
EXEC_NAME="$4"
STAGING_ROOT="$5"

# Wait for the running app to exit cleanly (up to 30 seconds).
i=0
while [ "$i" -lt 60 ] && kill -0 "$OLD_PID" 2>/dev/null; do
    sleep 0.5
    i=$((i + 1))
done

# The archives hold the app files at their root, so the install folder can also hold files of the user:
# only the entries of the package (executable, _internal, runtime, licenses) are replaced.
NAMES="$STAGING_ROOT/package-entries"
BACKUP_DIR="$INSTALL_DIR/.update-backup.$$"
ls -A "$STAGED_DIR" > "$NAMES"
mkdir "$BACKUP_DIR"

restore() {
    while IFS= read -r NAME; do
        if [ -e "$BACKUP_DIR/$NAME" ] || [ -L "$BACKUP_DIR/$NAME" ]; then
            rm -rf -- "$INSTALL_DIR/$NAME"
            mv -- "$BACKUP_DIR/$NAME" "$INSTALL_DIR/$NAME"
        fi
    done < "$NAMES"
    rm -rf -- "$BACKUP_DIR"
}

while IFS= read -r NAME; do
    if [ -e "$INSTALL_DIR/$NAME" ] || [ -L "$INSTALL_DIR/$NAME" ]; then
        if ! mv -- "$INSTALL_DIR/$NAME" "$BACKUP_DIR/$NAME"; then
            restore
            nohup "$INSTALL_DIR/$EXEC_NAME" >/dev/null 2>&1 &
            exit 1
        fi
    fi
done < "$NAMES"

while IFS= read -r NAME; do
    if ! mv -- "$STAGED_DIR/$NAME" "$INSTALL_DIR/$NAME"; then
        # Every old entry is in the backup now, so the entries with these names are all new.
        while IFS= read -r NEW; do
            rm -rf -- "$INSTALL_DIR/$NEW"
        done < "$NAMES"
        restore
        nohup "$INSTALL_DIR/$EXEC_NAME" >/dev/null 2>&1 &
        exit 1
    fi
done < "$NAMES"

chmod +x "$INSTALL_DIR/$EXEC_NAME"
rm -rf -- "$BACKUP_DIR" "$STAGING_ROOT"
nohup "$INSTALL_DIR/$EXEC_NAME" >/dev/null 2>&1 &
"""
    with open(script_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(script)
    os.chmod(script_path, 0o700)
    return script_path


def _write_windows_apply_script(staging_root: str) -> str:
    script_path = os.path.join(staging_root, "apply_update.ps1")
    script = r"""param(
    [Parameter(Mandatory = $true)][int]$OldPid,
    [Parameter(Mandatory = $true)][string]$InstallDir,
    [Parameter(Mandatory = $true)][string]$StagedDir,
    [Parameter(Mandatory = $true)][string]$ExeName,
    [Parameter(Mandatory = $true)][string]$StagingRoot
)

$ErrorActionPreference = "Stop"

try {
    Wait-Process -Id $OldPid -Timeout 30 -ErrorAction SilentlyContinue
} catch {
}
Start-Sleep -Milliseconds 800

$exePath = Join-Path $InstallDir $ExeName

function Move-WithRetry([string]$Source, [string]$Destination) {
    # Helper processes of the old app can hold its files for a moment after it exits.
    for ($i = 0; $i -lt 20; $i++) {
        try {
            Move-Item -LiteralPath $Source -Destination $Destination -Force
            return
        } catch {
            Start-Sleep -Milliseconds 500
        }
    }
    Move-Item -LiteralPath $Source -Destination $Destination -Force
}

function Restore-Backup([string[]]$Names, [string]$Backup) {
    foreach ($name in $Names) {
        $saved = Join-Path $Backup $name
        if (Test-Path -LiteralPath $saved) {
            $target = Join-Path $InstallDir $name
            if (Test-Path -LiteralPath $target) {
                Remove-Item -LiteralPath $target -Recurse -Force -ErrorAction SilentlyContinue
            }
            Move-Item -LiteralPath $saved -Destination $target -Force
        }
    }
    Remove-Item -LiteralPath $Backup -Recurse -Force -ErrorAction SilentlyContinue
}

# The archives hold the app files at their root, so the install folder can also hold files of the user:
# only the entries of the package (executable, _internal, runtime, licenses) are replaced.
$names = @(Get-ChildItem -LiteralPath $StagedDir -Force | ForEach-Object { $_.Name })
$backup = Join-Path $InstallDir (".update-backup-" + $PID)
New-Item -ItemType Directory -Path $backup -Force | Out-Null

try {
    foreach ($name in $names) {
        $target = Join-Path $InstallDir $name
        if (Test-Path -LiteralPath $target) {
            Move-WithRetry $target (Join-Path $backup $name)
        }
    }
} catch {
    Restore-Backup $names $backup
    Start-Process -FilePath $exePath -WorkingDirectory $InstallDir
    exit 1
}

try {
    foreach ($name in $names) {
        $source = Join-Path $StagedDir $name
        if (Test-Path -LiteralPath $source -PathType Container) {
            & robocopy $source (Join-Path $InstallDir $name) /E /R:8 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
        } else {
            & robocopy $StagedDir $InstallDir $name /R:8 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
        }
        if ($LASTEXITCODE -ge 8) {
            throw "robocopy failed with exit code $LASTEXITCODE"
        }
    }
} catch {
    # Every old entry is in the backup now, so the entries with these names are all new.
    foreach ($name in $names) {
        $target = Join-Path $InstallDir $name
        if (Test-Path -LiteralPath $target) {
            Remove-Item -LiteralPath $target -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    Restore-Backup $names $backup
    Start-Process -FilePath $exePath -WorkingDirectory $InstallDir
    exit 1
}

Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction SilentlyContinue
Start-Process -FilePath $exePath -WorkingDirectory $InstallDir

Start-Sleep -Milliseconds 500
Remove-Item -LiteralPath $StagingRoot -Recurse -Force -ErrorAction SilentlyContinue
"""
    with open(script_path, "w", encoding="utf-8", newline="\r\n") as f:
        f.write(script)
    return script_path


def _is_dir_writable(path: str) -> bool:
    if not os.path.isdir(path):
        return False
    probe = os.path.join(path, f".assembly-stdio-write-test-{os.getpid()}")
    try:
        with open(probe, "w", encoding="utf-8") as f:
            f.write("")
        os.remove(probe)
        return True
    except OSError:
        return False


def _install_interpreter_update(
    result: UpdateCheckResult,
    info: AppInfo,
    data_dir: str,
    *,
    client: urllib.request.OpenerDirector,
    token: str,
    log: Optional[LogCallback],
    progress: Optional[ProgressCallback],
    cancel_event: Optional[threading.Event],
) -> InstallResult:
    asset = result.interpreter_asset
    if asset is None:
        raise RuntimeError("No interpreter JAR asset found in the release.")

    version = result.latest_interpreter_version or "latest"
    # Always in the user data folder, on every OS: the bundled JAR can be read-only (/Applications, Program Files)
    # or locked by the running JVM, and in a source checkout it is a tracked file or a custom build of antlr-impl.
    dest_dir = os.path.join(data_dir, "interpreter")
    os.makedirs(dest_dir, exist_ok=True)
    final_path = os.path.join(dest_dir, f"antlr-impl-{version}.jar")

    fd, tmp_path = tempfile.mkstemp(prefix=".interpreter-", suffix=".jar.tmp", dir=dest_dir)
    os.close(fd)
    try:
        _download_and_verify_asset(
            client,
            asset,
            result.interpreter_checksum_asset,
            tmp_path,
            token=token,
            log=log,
            progress=progress,
            cancel_event=cancel_event,
        )
        _emit_progress(progress, 0, 0, "Verifying interpreter JAR classes and archive integrity...")
        embedded_version = verify_interpreter_jar(tmp_path)
        _emit_log(
            log,
            f"Verified JAR integrity and required bridge/parser classes (version: {embedded_version or version}).",
        )
        os.replace(tmp_path, final_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise

    jvm_running = _is_jvm_running()
    _emit_log(log, f"Installed antlr-impl {version} to {final_path}")
    if info.interpreter_source == "Custom (settings.ini)":
        _emit_log(log, "The interpreter set in settings.ini ([editor] interpreter) stays active: remove it to use this one.")
    if jvm_running:
        _emit_log(log, "The Java runtime is already active in this session; restart Assembly Stdio to use the new JAR.")
    else:
        _emit_log(log, "The updated interpreter is active immediately for the next run.")

    _emit_progress(progress, 100, 100, f"Installed antlr-impl {version}")
    return InstallResult(
        kind="interpreter",
        summary=(
            f"Installed antlr-impl {version}. Restart Assembly Stdio to load it."
            if jvm_running
            else f"Installed antlr-impl {version}."
        ),
        needs_restart=jvm_running,
        relaunch_command=_current_relaunch_command(info) if jvm_running else [],
        updated_jar_path=final_path,
        updated_jar_version=version,
    )


def _install_app_update(
    result: UpdateCheckResult,
    info: AppInfo,
    data_dir: str,
    *,
    client: urllib.request.OpenerDirector,
    token: str,
    log: Optional[LogCallback],
    progress: Optional[ProgressCallback],
    cancel_event: Optional[threading.Event],
) -> InstallResult:
    asset = result.app_asset
    if asset is None:
        raise RuntimeError("No matching platform package asset was found in the release.")

    version = result.latest_app_version or "latest"
    updates_dir = os.path.join(data_dir, "updates")
    os.makedirs(updates_dir, exist_ok=True)
    staging_root = tempfile.mkdtemp(prefix=f"v{version}-", dir=updates_dir)
    archive_path = os.path.join(staging_root, asset.name)

    try:
        _download_and_verify_asset(
            client,
            asset,
            result.app_checksum_asset,
            archive_path,
            token=token,
            log=log,
            progress=progress,
            cancel_event=cancel_event,
        )

        # macOS (.pkg): run native installer with administrator privileges
        if asset.name.endswith(".pkg"):
            _emit_progress(progress, 0, 0, "Running macOS installer (authentication required)...")
            _emit_log(log, f"Launching macOS installer for {asset.name} (/Applications/AssemblyStdio.app)...")
            cmd = [
                "osascript",
                "-e",
                "on run argv",
                "-e",
                'do shell script "/usr/sbin/installer -pkg " & quoted form of (item 1 of argv) & " -target /" '
                "with administrator privileges",
                "-e",
                "end run",
                # The path is absolute, so osascript cannot take it for an option; a "--" would become item 1.
                archive_path,
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True)
            for stream in (proc.stdout, proc.stderr):
                for line in (stream or "").splitlines():
                    if line.strip():
                        _emit_log(log, line.strip())
            if proc.returncode != 0:
                _emit_log(log, f"Installer did not complete (exit {proc.returncode}). Verified package kept at: {archive_path}")
                return InstallResult(
                    kind="manual",
                    summary="macOS installation was cancelled or failed. You can open the verified .pkg manually.",
                    manual_artifact_path=archive_path,
                )
            shutil.rmtree(staging_root, ignore_errors=True)
            _emit_progress(progress, 100, 100, f"Installed Assembly Stdio v{version}")
            _emit_log(log, f"Assembly Stdio v{version} installed to /Applications/AssemblyStdio.app.")
            return InstallResult(
                kind="app",
                summary=f"Assembly Stdio v{version} installed. Restart to launch the new version.",
                needs_restart=True,
                relaunch_command=["/bin/sh", "-c", 'sleep 1; open -n "$1"', "_", "/Applications/AssemblyStdio.app"],
            )

        # Linux (.tar.gz) & Windows (.zip): extract and verify executable in staging
        staged_dir = os.path.join(staging_root, "extracted")
        _emit_progress(progress, 0, 0, f"Extracting {asset.name}...")
        _emit_log(log, f"Extracting {asset.name} into staging directory...")
        if asset.name.endswith(".tar.gz"):
            safe_extract_tar(archive_path, staged_dir)
            exe_name = "AssemblyStdio"
        elif asset.name.endswith(".zip"):
            safe_extract_zip(archive_path, staged_dir)
            exe_name = "AssemblyStdio.exe"
        else:
            raise RuntimeError(f"Unsupported package archive format: {asset.name}")

        staged_exe = os.path.join(staged_dir, exe_name)
        if not os.path.isfile(staged_exe):
            raise RuntimeError(f"Expected executable '{exe_name}' was not found inside {asset.name}")
        _emit_log(log, f"Verified extracted package executable: {exe_name}")

        install_dir = os.path.dirname(os.path.abspath(info.app_executable))
        writable = _is_dir_writable(install_dir)

        if asset.name.endswith(".tar.gz"):
            if not writable:
                shutil.rmtree(staged_dir, ignore_errors=True)
                manual_cmd = f'sudo tar -xzf "{archive_path}" -C "{install_dir}"'
                _emit_log(log, f"Install folder {install_dir} is not writable by the current user.")
                _emit_log(log, f"Verified archive saved to: {archive_path}")
                _emit_log(log, f"Install manually with: {manual_cmd}")
                _emit_progress(progress, 100, 100, "Verified archive ready for manual install")
                return InstallResult(
                    kind="manual",
                    summary=f"Install folder requires root privileges. Verified archive saved to {archive_path}.",
                    manual_artifact_path=archive_path,
                    manual_command=manual_cmd,
                )

            os.remove(archive_path)
            script_path = _write_linux_apply_script(staging_root)
            _emit_log(log, f"Staged Assembly Stdio v{version}. Ready to apply and restart.")
            _emit_progress(progress, 100, 100, f"Ready to restart and apply v{version}")
            return InstallResult(
                kind="app",
                summary=f"Assembly Stdio v{version} downloaded and verified. Click Restart & Apply to finish.",
                needs_restart=True,
                apply_command=["/bin/sh", script_path, str(os.getpid()), install_dir, staged_dir, exe_name, staging_root],
            )

        # Windows (.zip)
        os.remove(archive_path)
        script_path = _write_windows_apply_script(staging_root)
        ps_args = [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            script_path,
            "-OldPid",
            str(os.getpid()),
            "-InstallDir",
            install_dir,
            "-StagedDir",
            staged_dir,
            "-ExeName",
            exe_name,
            "-StagingRoot",
            staging_root,
        ]
        elevated_args = subprocess.list2cmdline(ps_args[1:])
        if not writable:
            _emit_log(log, f"Install folder {install_dir} requires administrator permission (UAC prompt on restart).")
        _emit_log(log, f"Staged Assembly Stdio v{version}. Ready to apply and restart.")
        _emit_progress(progress, 100, 100, f"Ready to restart and apply v{version}")
        return InstallResult(
            kind="app",
            summary=f"Assembly Stdio v{version} downloaded and verified. Click Restart & Apply to finish.",
            needs_restart=True,
            apply_command=ps_args,
            apply_needs_elevation=not writable,
            apply_elevated_args=elevated_args,
        )
    except Exception:
        shutil.rmtree(staging_root, ignore_errors=True)
        raise


def install_update(
    result: UpdateCheckResult,
    info: AppInfo,
    data_dir: str,
    *,
    log: Optional[LogCallback] = None,
    progress: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
    opener: Optional[urllib.request.OpenerDirector] = None,
) -> InstallResult:
    """Download, verify, and install (or stage for restart) the resolved update."""
    token = _auth_token()
    client = opener or _build_opener()

    if result.kind == "app":
        return _install_app_update(
            result, info, data_dir, client=client, token=token, log=log, progress=progress, cancel_event=cancel_event
        )
    if result.kind == "interpreter":
        return _install_interpreter_update(
            result, info, data_dir, client=client, token=token, log=log, progress=progress, cancel_event=cancel_event
        )
    raise RuntimeError(f"No automatically installable update (status: {result.kind}).")


def launch_restart_action(install_result: InstallResult) -> bool:
    """Spawn the detached update applier or relaunch command so the running app can exit cleanly."""
    if install_result.apply_command:
        if os.name == "nt":
            if install_result.apply_needs_elevation:
                rc = ctypes.windll.shell32.ShellExecuteW(
                    None, "runas", "powershell.exe", install_result.apply_elevated_args, None, 0
                )
                return rc > 32
            flags = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            subprocess.Popen(install_result.apply_command, close_fds=True, creationflags=flags)
            return True
        subprocess.Popen(
            install_result.apply_command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        return True

    if install_result.relaunch_command:
        if os.name == "nt":
            flags = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
            subprocess.Popen(install_result.relaunch_command, close_fds=True, creationflags=flags)
            return True
        subprocess.Popen(
            install_result.relaunch_command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        return True

    return False

"""
Runtime version, commit, and SHA-256 hash inspection for Assembly Stdio and its bundled interpreter.
Kept free of Qt widget imports so it can be unit-tested standalone and reused by both the UI and updater.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

DEFAULT_APP_REPO = "MarkTheRealCoder/Assembly-UI"
DEFAULT_INTERPRETER_REPO = "atom7xyz/antlr-impl"
DEFAULT_INTERPRETER_MAJOR = 1

SEMVER_STABLE_PATTERN = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
PYPROJECT_VERSION_PATTERN = re.compile(r'^\s*version\s*=\s*"([^"]+)"', re.MULTILINE)


def parse_stable_semver(tag: str) -> Optional[tuple[int, int, int]]:
    """Parse a stable semantic version tag such as '1.2.0' or 'v1.2.2'; return None for dev/pre-release tags."""
    if not tag:
        return None
    match = SEMVER_STABLE_PATTERN.match(tag.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def sha256_file(path: str) -> str:
    """Compute the lowercase hex SHA-256 digest of a file."""
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def read_jar_pom_version(jar_path: str) -> Optional[str]:
    """Read the Maven project version embedded in an antlr-impl JAR, if present."""
    if not jar_path or not os.path.isfile(jar_path):
        return None
    try:
        with zipfile.ZipFile(jar_path, "r") as zf:
            raw = zf.read("META-INF/maven/xyz.atom7/antlr-impl/pom.properties").decode("utf-8", errors="replace")
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    for line in raw.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == "version":
            return value.strip() or None
    return None


def read_build_info(resources_dir: str) -> dict:
    """Load CI-generated resources/build_info.json if present; return an empty dict otherwise."""
    if not resources_dir:
        return {}
    path = os.path.join(resources_dir, "build_info.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def read_pyproject_version(repo_dir: str) -> Optional[str]:
    path = os.path.join(repo_dir, "pyproject.toml")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            match = PYPROJECT_VERSION_PATTERN.search(f.read())
        return match.group(1).strip() if match else None
    except OSError:
        return None


def read_git_info(repo_dir: str) -> tuple[Optional[str], Optional[str]]:
    """Return (commit_sha, describe_label) for a source checkout, or (None, None) if unavailable."""
    if not repo_dir or not os.path.exists(os.path.join(repo_dir, ".git")):
        return None, None
    kwargs = {
        "cwd": repo_dir,
        "capture_output": True,
        "text": True,
        "timeout": 2,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    commit: Optional[str] = None
    describe: Optional[str] = None
    try:
        res = subprocess.run(["git", "rev-parse", "HEAD"], **kwargs)
        if res.returncode == 0:
            commit = res.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None, None

    try:
        res = subprocess.run(["git", "describe", "--tags", "--always", "--dirty"], **kwargs)
        if res.returncode == 0:
            describe = res.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        pass
    return commit, describe


def read_java_runtime_version(runtime_home: Optional[str]) -> Optional[str]:
    """Read JAVA_VERSION from a JDK/jlink runtime's release file without launching the JVM."""
    if not runtime_home:
        return None
    release = os.path.join(runtime_home, "release")
    if not os.path.isfile(release):
        return None
    try:
        with open(release, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("JAVA_VERSION="):
                    return line.split("=", 1)[1].strip().strip('"') or None
    except OSError:
        pass
    return None


def current_platform_target() -> Optional[str]:
    """Return the GitHub Release asset target key for the current OS and CPU architecture."""
    machine = platform.machine().lower()
    if os.name == "nt":
        return "windows-x64" if machine in ("amd64", "x86_64", "x64") else None
    sysname = platform.system()
    if sysname == "Darwin":
        if machine in ("arm64", "aarch64"):
            return "macos-arm64"
        if machine in ("x86_64", "amd64"):
            return "macos-x64"
        return None
    if sysname == "Linux":
        return "linux-x64" if machine in ("x86_64", "amd64") else None
    return None


def resolve_active_interpreter(
    bundled_jar: str,
    settings_jar: Optional[str] = None,
    updated_jar: Optional[str] = None,
    bundled_version: Optional[str] = None,
) -> tuple[str, str]:
    """
    Choose the active interpreter JAR and its source label.
    Priority:
      1. Explicit [editor] interpreter override in settings.ini (if the file exists)
      2. Updater-installed JAR in user data (only if strictly newer than the bundled JAR)
      3. Bundled JAR in resources/antlr_lexers/interpreter.jar
    """
    if settings_jar and os.path.isfile(settings_jar):
        return settings_jar, "Custom (settings.ini)"

    if updated_jar and os.path.isfile(updated_jar):
        updated_ver = read_jar_pom_version(updated_jar)
        updated_sem = parse_stable_semver(updated_ver or "")
        effective_bundled_ver = bundled_version or read_jar_pom_version(bundled_jar)
        bundled_sem = parse_stable_semver(effective_bundled_ver or "")
        if updated_sem is not None and (bundled_sem is None or updated_sem > bundled_sem):
            return updated_jar, "Updated"

    return bundled_jar, "Bundled"


@dataclass(frozen=True)
class AppInfo:
    app_version: str
    app_version_raw: str
    app_commit: str
    app_repo: str
    app_executable: str
    app_sha256: str
    is_frozen: bool
    build_target: str
    built_at: str
    interpreter_version: str
    interpreter_repo: str
    interpreter_major: int
    interpreter_path: str
    interpreter_source: str
    interpreter_sha256: str
    interpreter_expected_sha256: str
    interpreter_hash_verified: Optional[bool]
    python_version: str
    pyqt_version: str
    java_version: str
    os_info: str

    def format_clipboard_text(self) -> str:
        commit_text = self.app_commit or "unknown"
        exec_hash = self.app_sha256 or "N/A (running from source)"
        interp_hash = self.interpreter_sha256 or "unavailable"
        verified_note = ""
        if self.interpreter_hash_verified is True:
            verified_note = " (verified against build manifest)"
        elif self.interpreter_hash_verified is False:
            verified_note = f" (differs from build manifest: {self.interpreter_expected_sha256})"

        lines = [
            f"Assembly Stdio {self.app_version}",
            f"App Commit: {commit_text}",
            f"Build Target: {self.build_target}" + (f" ({self.built_at})" if self.built_at else ""),
            f"Executable SHA-256: {exec_hash}",
            f"Interpreter (antlr-impl): {self.interpreter_version} [{self.interpreter_source}]",
            f"Interpreter SHA-256: {interp_hash}{verified_note}",
            f"Interpreter Path: {self.interpreter_path or 'not found'}",
            f"Runtime: Python {self.python_version} | PyQt {self.pyqt_version} | Java {self.java_version}",
            f"System: {self.os_info}",
        ]
        return "\n".join(lines)


def collect_app_info(
    *,
    app_root_dir: str,
    resources_dir: str,
    bundled_jar: str,
    settings_jar: Optional[str] = None,
    updated_jar: Optional[str] = None,
    runtime_home: Optional[str] = None,
    pyqt_version: str = "unknown",
    is_frozen: Optional[bool] = None,
    executable: Optional[str] = None,
) -> AppInfo:
    """Gather versions, commit hash, and live SHA-256 hashes for the application and interpreter."""
    frozen = getattr(sys, "frozen", False) if is_frozen is None else is_frozen
    exec_path = executable or (sys.executable if frozen else os.path.join(app_root_dir, "source", "main.py"))

    build_info = read_build_info(resources_dir)
    app_repo = str(build_info.get("app_repo") or DEFAULT_APP_REPO)
    interpreter_repo = str(build_info.get("interpreter_repo") or DEFAULT_INTERPRETER_REPO)
    try:
        interpreter_major = int(build_info.get("interpreter_major") or DEFAULT_INTERPRETER_MAJOR)
    except (TypeError, ValueError):
        interpreter_major = DEFAULT_INTERPRETER_MAJOR

    built_at = str(build_info.get("built_at") or "")
    bundled_version = str(build_info.get("interpreter_version") or "")
    expected_interp_sha = str(build_info.get("interpreter_sha256") or "").lower()

    if frozen:
        raw_version = str(build_info.get("app_version") or "0.0.0-dev")
        app_version = raw_version
        app_commit = str(build_info.get("app_commit") or "")
        build_target = str(build_info.get("build_target") or current_platform_target() or "unknown")
        app_sha256 = sha256_file(exec_path) if os.path.isfile(exec_path) else ""
    else:
        git_commit, git_describe = read_git_info(app_root_dir)
        app_commit = git_commit or str(build_info.get("app_commit") or "")
        if git_describe and parse_stable_semver(git_describe) is not None:
            raw_version = git_describe.lstrip("v")
            app_version = f"{raw_version} (source)"
        elif git_describe:
            raw_version = "0.0.0-dev"
            app_version = f"{git_describe} (source)"
        else:
            pyproj = read_pyproject_version(app_root_dir) or "0.0.0-dev"
            raw_version = pyproj
            app_version = f"{pyproj} (source)"
        build_target = "source"
        app_sha256 = ""

    active_jar, jar_source = resolve_active_interpreter(
        bundled_jar=bundled_jar,
        settings_jar=settings_jar,
        updated_jar=updated_jar,
        bundled_version=bundled_version or None,
    )

    jar_sha256 = sha256_file(active_jar) if active_jar and os.path.isfile(active_jar) else ""
    pom_version = read_jar_pom_version(active_jar)
    if jar_source == "Bundled":
        interpreter_version = pom_version or bundled_version or "unknown"
    else:
        interpreter_version = pom_version or "unknown"

    hash_verified: Optional[bool] = None
    if jar_source == "Bundled" and expected_interp_sha and jar_sha256:
        hash_verified = jar_sha256 == expected_interp_sha

    java_ver = (
        read_java_runtime_version(runtime_home)
        or str(build_info.get("java_version") or "")
        or "system"
    )
    os_info = f"{platform.system()} {platform.release()} ({platform.machine()})"

    return AppInfo(
        app_version=app_version,
        app_version_raw=raw_version,
        app_commit=app_commit,
        app_repo=app_repo,
        app_executable=exec_path,
        app_sha256=app_sha256,
        is_frozen=frozen,
        build_target=build_target,
        built_at=built_at,
        interpreter_version=interpreter_version,
        interpreter_repo=interpreter_repo,
        interpreter_major=interpreter_major,
        interpreter_path=active_jar,
        interpreter_source=jar_source,
        interpreter_sha256=jar_sha256,
        interpreter_expected_sha256=expected_interp_sha,
        interpreter_hash_verified=hash_verified,
        python_version=platform.python_version(),
        pyqt_version=pyqt_version,
        java_version=java_ver,
        os_info=os_info,
    )


def _find_bundled_runtime(app_root_dir: str) -> Optional[str]:
    bases = [app_root_dir]
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(sys.executable)
        bases[:0] = [exe_dir, os.path.join(exe_dir, os.pardir, "Resources")]
    for base in bases:
        home = os.path.join(base, "runtime")
        if os.path.isdir(home):
            return os.path.normpath(home)
    return None


def collect_runtime_app_info() -> AppInfo:
    """Collect AppInfo using the running Qt application's paths and settings."""
    from PyQt5.QtCore import PYQT_VERSION_STR

    from source.filesystem import find_path
    from source.filesystem.Folder import app_root, resources_root
    from source.interface.shared import Settings

    root = app_root()
    res_dir = resources_root()
    bundled_jar = find_path("interpreter.jar")
    settings_jar = Settings.get("editor/interpreter", None, _type=str)
    updated_jar = Settings.get("updater/interpreter", None, _type=str)
    return collect_app_info(
        app_root_dir=root,
        resources_dir=res_dir,
        bundled_jar=bundled_jar,
        settings_jar=settings_jar,
        updated_jar=updated_jar,
        runtime_home=_find_bundled_runtime(root),
        pyqt_version=PYQT_VERSION_STR,
    )


def quick_app_version() -> str:
    """Fast app version lookup for QApplication.setApplicationVersion at startup (avoids hashing)."""
    if getattr(sys, "frozen", False):
        root = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    else:
        root = str(Path(__file__).resolve().parents[2])
    res_dir = os.path.join(root, "resources")
    info = read_build_info(res_dir if os.path.isdir(res_dir) else root)
    if info.get("app_version"):
        return str(info["app_version"])
    return read_pyproject_version(root) or "1.0.0"

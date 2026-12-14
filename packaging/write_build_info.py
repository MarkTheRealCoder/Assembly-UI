"""
Writes build metadata (app version, git commit, target platform, interpreter version and SHA-256)
to resources/build_info.json before PyInstaller packages the application.

    python packaging/write_build_info.py \
        --app-version 1.2.2 \
        --app-commit "$GITHUB_SHA" \
        --build-target linux-x64 \
        --interpreter-version 1.2.0 \
        --interpreter-jar resources/antlr_lexers/interpreter.jar \
        --output resources/build_info.json
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import sys
import zipfile


def sha256_file(path: str) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def read_jar_pom_version(jar_path: str) -> str:
    try:
        with zipfile.ZipFile(jar_path, "r") as zf:
            raw = zf.read("META-INF/maven/xyz.atom7/antlr-impl/pom.properties").decode("utf-8", errors="replace")
    except (OSError, KeyError, zipfile.BadZipFile):
        return ""
    for line in raw.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == "version":
            return value.strip()
    return ""


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Write build metadata JSON for the About dialog and updater.")
    parser.add_argument("--app-version", required=True)
    parser.add_argument("--app-commit", default="")
    parser.add_argument("--app-repo", default="MarkTheRealCoder/Assembly-UI")
    parser.add_argument("--build-target", default="")
    parser.add_argument("--interpreter-version", default="")
    parser.add_argument("--interpreter-repo", default="atom7xyz/antlr-impl")
    parser.add_argument("--interpreter-major", type=int, default=1)
    parser.add_argument("--interpreter-jar", required=True)
    parser.add_argument("--expected-sha256", default="")
    parser.add_argument("--java-version", default="")
    parser.add_argument("--output", default=os.path.join("resources", "build_info.json"))
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if not os.path.isfile(args.interpreter_jar):
        print(f"Interpreter JAR not found: {args.interpreter_jar}", file=sys.stderr)
        return 1

    jar_sha256 = sha256_file(args.interpreter_jar)
    if args.expected_sha256 and jar_sha256 != args.expected_sha256.lower():
        print(
            f"Interpreter JAR SHA-256 mismatch: got {jar_sha256}, expected {args.expected_sha256}",
            file=sys.stderr,
        )
        return 1

    interpreter_version = args.interpreter_version.strip() or read_jar_pom_version(args.interpreter_jar)
    built_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    payload = {
        "app_version": args.app_version.strip(),
        "app_commit": args.app_commit.strip(),
        "app_repo": args.app_repo.strip(),
        "build_target": args.build_target.strip(),
        "built_at": built_at,
        "interpreter_version": interpreter_version,
        "interpreter_repo": args.interpreter_repo.strip(),
        "interpreter_major": args.interpreter_major,
        "interpreter_sha256": jar_sha256,
        "java_version": args.java_version.strip(),
    }

    out_dir = os.path.dirname(os.path.abspath(args.output))
    os.makedirs(out_dir, exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
        f.write("\n")

    print(f"Wrote build metadata to {args.output}: app={payload['app_version']}, interpreter={interpreter_version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

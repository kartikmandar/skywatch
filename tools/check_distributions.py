"""Verify that release artifacts contain the planner and exclude local files."""

import sys
import tarfile
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

PRIVATE_NAMES = {
    ".git", ".venv", ".DS_Store", "__pycache__", ".env", "private", "reports", "sites",
}
LOCAL_PATHS = tuple(b"/" + component for component in (b"Volumes/ExternalDrive/", b"Users/", b".codex/"))


def check_member(name, content):
    path = PurePosixPath(name)
    if (path.is_absolute() or ".." in path.parts or set(path.parts) & PRIVATE_NAMES
            or any(part.startswith(".env.") or part.endswith((".local.json", ".local.md")) for part in path.parts)):
        raise ValueError(f"Unexpected member in distribution: {name}")
    if content is not None and any(marker in content for marker in LOCAL_PATHS):
        raise ValueError(f"Local filesystem path found in distribution: {name}")


def check_wheel(path):
    with ZipFile(path) as archive:
        names = archive.namelist()
        for name in names:
            check_member(name, archive.read(name))
        required = ("targets.csv", "targets.csv.license", "defaults.json", "sydney.json", "entry_points.txt",
                    "LICENSE", "THIRD_PARTY.md", "index.html", "styles.css", "app.js", "horizon-trace.js",
                    "xisf-metadata.js", "push-worker.js", "skywatch.webmanifest", "skywatch-icon.png")
        for filename in required:
            if not any(PurePosixPath(name).name == filename for name in names):
                raise ValueError(f"{path.name} is missing {filename}")


def check_sdist(path):
    with tarfile.open(path, "r:gz") as archive:
        names = set()
        for member in archive:
            if member.isdir():
                check_member(member.name, None)
                continue
            if not member.isfile():
                raise ValueError(f"Unexpected link or special file: {member.name}")
            with archive.extractfile(member) as stream:
                check_member(member.name, stream.read())
            parts = PurePosixPath(member.name).parts[1:]
            if parts[:1] == ("desktop",) and any(
                part in {"binaries", "target", "node_modules", "macos-preview"} for part in parts
            ):
                raise ValueError(f"Desktop build result found in source distribution: {member.name}")
            names.add(PurePosixPath(*parts).as_posix())
        required = (
            "pyproject.toml", "README.md", "INSTALL.md", "THIRD_PARTY.md", "LICENSE", "CONTRIBUTING.md",
            "SELF-HOST.md", "Dockerfile", "compose.yaml", ".dockerignore", "WEB-DESKTOP-PLAN.md",
            "skywatch_app/targets.csv.license", "skywatch_app/web_assets/index.html",
            "skywatch_app/web_assets/styles.css", "skywatch_app/web_assets/app.js", "desktop/README.md",
            "tools/sync_hosted_reports.py", "tools/pull_hosted_report.py",
            "desktop/python/backend.py", "desktop/python/build_backend.py", "desktop/python/smoke_backend.py",
            "desktop/make-macos-preview.sh", "desktop/package-lock.json", "desktop/src-tauri/Cargo.lock",
            "desktop/src-tauri/tauri.conf.json", "desktop/src-tauri/src/main.rs",
        )
        for filename in required:
            if filename not in names:
                raise ValueError(f"{path.name} is missing {filename}")


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: python tools/check_distributions.py DIST_DIRECTORY")
    directory = Path(sys.argv[1])
    wheels = sorted(directory.glob("*.whl"))
    sdists = sorted(directory.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise SystemExit("expected one wheel and one source distribution")
    check_wheel(wheels[0])
    check_sdist(sdists[0])
    print(f"Verified package contents: {wheels[0].name} and {sdists[0].name}")


if __name__ == "__main__":
    main()

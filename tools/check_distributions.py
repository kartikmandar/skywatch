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
                    "LICENSE", "THIRD_PARTY.md")
        for filename in required:
            if not any(PurePosixPath(name).name == filename for name in names):
                raise ValueError(f"{path.name} is missing {filename}")


def check_sdist(path):
    with tarfile.open(path, "r:gz") as archive:
        names = []
        for member in archive:
            if member.isdir():
                check_member(member.name, None)
                continue
            if not member.isfile():
                raise ValueError(f"Unexpected link or special file: {member.name}")
            with archive.extractfile(member) as stream:
                check_member(member.name, stream.read())
            names.append(PurePosixPath(member.name).name)
        for filename in ("pyproject.toml", "README.md", "INSTALL.md", "THIRD_PARTY.md", "targets.csv.license",
                         "LICENSE", "CONTRIBUTING.md"):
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

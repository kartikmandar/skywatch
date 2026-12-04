"""Freeze the Sky Watch desktop helper using the current platform's CPython."""

import argparse
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path


APP_DATA = (
    "defaults.json", "targets.csv", "targets.csv.license", "examples/sydney.json",
    "web_assets/index.html", "web_assets/styles.css", "web_assets/app.js",
)

TARGETS = {
    "macosx-arm64": "aarch64-apple-darwin",
    "macosx-x86_64": "x86_64-apple-darwin",
    "linux-aarch64": "aarch64-unknown-linux-gnu",
    "linux-x86_64": "x86_64-unknown-linux-gnu",
    "win-amd64": "x86_64-pc-windows-msvc",
}


def target_triple():
    current = sysconfig.get_platform()
    if current.startswith("macosx-"):
        current = "macosx-" + current.rsplit("-", 1)[-1]
    try:
        return TARGETS[current]
    except KeyError:
        raise SystemExit(f"No desktop backend target for {current}.") from None


def main():
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help="directory containing skywatch_app")
    args = parser.parse_args()
    source = args.source.resolve()
    if not (source / "skywatch_app" / "web.py").is_file():
        parser.error("--source must contain the Sky Watch browser preview package")

    suffix = ".exe" if sys.platform == "win32" else ""
    executable = "skywatch-backend"
    target = here.parent / "src-tauri" / "binaries" / f"{executable}-{target_triple()}{suffix}"
    target.parent.mkdir(parents=True, exist_ok=True)
    data_args = []
    for name in APP_DATA:
        resource = Path("skywatch_app") / name
        if not (source / resource).is_file():
            parser.error(f"missing application resource: {resource}")
        data_args += ["--add-data", f"{source / resource}:{resource.parent.as_posix()}"]
    with tempfile.TemporaryDirectory(prefix="skywatch-freeze-") as temp_dir:
        temp = Path(temp_dir)
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--console", "--onefile",
            "--name", executable, "--distpath", str(temp / "dist"), "--workpath", str(temp / "work"),
            "--specpath", str(temp), "--paths", str(source), *data_args,
            "--collect-data", "tzdata", "--collect-data", "certifi", "--hidden-import", "uvicorn.loops.asyncio",
            "--hidden-import", "uvicorn.protocols.http.h11_impl", "--hidden-import", "uvicorn.lifespan.on",
            str(here / "backend.py"),
        ], cwd=here, check=True)
        shutil.copy2(temp / "dist" / (executable + suffix), target)
    print(target)


if __name__ == "__main__":
    main()

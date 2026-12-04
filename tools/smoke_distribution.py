"""Smoke-test the base wheel and its local dashboard in a clean environment."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

SERVER_TIMEOUT = 12
HTTP_TIMEOUT = 4
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def await_web(process, log, opener):
    deadline = time.monotonic() + SERVER_TIMEOUT
    prefix = "Open Sky Watch at "
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"the installed web launcher exited early ({process.returncode})")
        for line in log.read_text(encoding="utf-8").splitlines():
            if not line.startswith(prefix):
                continue
            address = urlsplit(line.removeprefix(prefix))
            token = address.fragment.removeprefix("session=")
            if (address.scheme != "http" or address.hostname != "127.0.0.1" or not address.port
                    or not address.fragment.startswith("session=") or not token):
                raise ValueError("the installed web launcher did not produce a loopback session link")
            origin = f"http://127.0.0.1:{address.port}"
            try:
                with opener.open(origin + "/", timeout=0.5) as response:
                    return origin, token, response.read()
            except OSError:
                break
        time.sleep(0.1)
    raise TimeoutError("the installed dashboard did not answer on loopback")


def stop_web(process, log, *, windows, ready):
    try:
        if process.poll() is None:
            process.send_signal(signal.CTRL_BREAK_EVENT if windows else signal.SIGTERM)
            process.wait(timeout=SERVER_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=HTTP_TIMEOUT)
        if ready:
            raise RuntimeError("the installed dashboard did not shut down cleanly") from exc
    if ready:
        deadline = time.monotonic() + HTTP_TIMEOUT
        while time.monotonic() < deadline:
            # The Windows console launcher may exit just before Uvicorn finishes.
            if "Application shutdown complete." in log.read_text(encoding="utf-8"):
                return
            time.sleep(0.1)
        raise RuntimeError("the installed dashboard did not complete its shutdown")


def smoke_web(skywatch, example, profile, *, windows):
    profile_file = example / "site.json"
    profile_file.write_text(profile, encoding="utf-8")
    log = example / "web.log"
    opener = build_opener(ProxyHandler({}))
    ready = False
    with log.open("wb") as output:
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0
        process = subprocess.Popen(
            [skywatch, "web", "--no-browser", "--site", profile_file,
             "--profiles-dir", example / "profiles", "--data-dir", example / "data"],
            cwd=example, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
            creationflags=flags,
        )
        try:
            origin, token, index = await_web(process, log, opener)
            ready = True
            for asset, content_types in (
                ("styles.css", {"text/css"}),
                ("app.js", {"application/javascript", "text/javascript"}),
            ):
                path = f"/assets/{asset}"
                with opener.open(origin + path, timeout=HTTP_TIMEOUT) as response:
                    if path.encode("ascii") not in index or response.headers.get_content_type() not in content_types:
                        raise ValueError(f"the installed dashboard did not serve its {asset} asset")
                    if not response.read().strip():
                        raise ValueError(f"the installed dashboard served an empty {asset} asset")

            demo_url = origin + "/api/v1/demo"
            try:
                with opener.open(demo_url, timeout=HTTP_TIMEOUT):
                    raise ValueError("the dashboard exposed its demo without a session")
            except HTTPError as exc:
                with exc:
                    if exc.code != 401:
                        raise ValueError(f"the dashboard rejected a missing session with HTTP {exc.code}") from exc

            headers = {"Authorization": f"Bearer {token}"}
            with opener.open(Request(demo_url, headers=headers), timeout=HTTP_TIMEOUT) as response:
                assessment = json.load(response)["assessment"]
            if (assessment["rain_verification"] != "unavailable"
                    or assessment["outdoor_call"] != "ATTENDED IMAGING ONLY"):
                raise ValueError("the dashboard demo did not report forecast-only attended imaging")
            with opener.open(Request(demo_url + "/chart", headers=headers), timeout=HTTP_TIMEOUT) as response:
                if response.headers.get_content_type() != "image/png" or response.read(len(PNG_SIGNATURE)) != PNG_SIGNATURE:
                    raise ValueError("the dashboard demo did not provide a valid PNG chart")
        finally:
            stop_web(process, log, windows=windows, ready=ready)
    print("Verified the installed web dashboard, local session, offline demo, and clean shutdown.")


def main():
    source = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="skywatch-smoke-") as directory:
        root = Path(directory)
        dist = root / "dist"
        environment = root / "environment"
        example = root / "example"
        example.mkdir()

        subprocess.run([sys.executable, "-m", "build", "--outdir", dist], cwd=source, check=True)
        subprocess.run([sys.executable, source / "tools" / "check_distributions.py", dist], check=True)
        wheel, = dist.glob("*.whl")
        subprocess.run([sys.executable, "-m", "venv", environment], check=True)

        windows = sys.platform == "win32"
        scripts = environment / ("Scripts" if windows else "bin")
        python = scripts / ("python.exe" if windows else "python")
        skywatch = scripts / ("skywatch.exe" if windows else "skywatch")
        subprocess.run([python, "-m", "pip", "install", wheel], cwd=example, check=True)
        subprocess.run([python, "-m", "pip", "check"], cwd=example, check=True)
        subprocess.run([
            python, "-c", "from importlib.util import find_spec; "
            "assert all(find_spec(name) is None for name in ('rasterio', 'astropy', 'fastapi', 'uvicorn'))",
        ], cwd=example, check=True)

        if windows:
            # Exercise the console entry point with Windows' legacy encoding for redirected output.
            os.environ["PYTHONUTF8"] = "0"
        result = json.loads(subprocess.check_output([skywatch, "observatory", "rehearse"], cwd=example,
                                                    encoding="utf-8", timeout=30))
        if not result["simulated"] or not result["passed"] or result["suites"].keys() != {"weather", "enclosure"}:
            raise ValueError("the installed wheel did not pass the hardware-free observatory rehearsal")
        print("Verified the installed observatory rehearsal without a site profile.")
        v3 = json.loads(subprocess.check_output([skywatch, "observatory", "rehearse", "--v3"], cwd=example,
                                                encoding="utf-8", timeout=30))
        if not v3["passed"] or not v3["simulated"] or v3["suites"]["enclosure"]["enclosure"] != "v3-twin-shutter":
            raise ValueError("the installed wheel did not pass the V3 twin-shutter rehearsal")
        print("Verified the installed V3 twin-shutter rehearsal.")
        profile = subprocess.check_output([skywatch, "example-profile"], cwd=example, encoding="utf-8")
        if json.loads(profile)["provider_preset"] != "global":
            raise ValueError("the installed wheel did not provide a global profile")
        demo = example / "demo"
        report = subprocess.check_output([skywatch, "demo", "--output-dir", demo], cwd=example, encoding="utf-8")
        if "Rain verification unavailable" not in report or not (demo / "report.md").is_file():
            raise ValueError("the installed wheel did not produce the forecast-only sample report")
        if not (demo / "forecast.png").read_bytes().startswith(PNG_SIGNATURE):
            raise ValueError("the installed wheel did not produce a valid PNG forecast chart")
        print("Verified the installed base wheel from an empty directory.")

        subprocess.run([python, "-m", "pip", "install", f"{wheel}[web]"], cwd=example, check=True)
        smoke_web(skywatch, example, profile, windows=windows)


if __name__ == "__main__":
    main()

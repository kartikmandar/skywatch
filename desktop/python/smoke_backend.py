"""Check readiness, authentication, offline rendering, and parent-driven shutdown."""

import argparse
import json
import queue
import subprocess
import tempfile
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener


READY = "SKYWATCH_READY "


def ready_url(process):
    messages = queue.Queue()

    def read_stream():
        for line in process.stdout:
            if line.startswith(READY):
                messages.put(line.removeprefix(READY).strip())
                return
        messages.put(None)

    threading.Thread(target=read_stream, daemon=True).start()
    try:
        url = messages.get(timeout=60)
    except queue.Empty as exc:
        raise RuntimeError("The desktop backend did not become ready") from exc
    if url is None:
        raise RuntimeError("The desktop backend exited before readiness")
    parts = urlsplit(url)
    token = parts.fragment.removeprefix("session=")
    if (parts.scheme != "http" or parts.hostname != "127.0.0.1" or parts.port is None
            or parts.path != "/" or not parts.fragment.startswith("session=") or len(token) != 43):
        raise RuntimeError("The desktop backend emitted an invalid readiness record")
    return f"http://127.0.0.1:{parts.port}", token


def check_dashboard(origin, token):
    opener = build_opener(ProxyHandler({}))
    auth = {"Authorization": f"Bearer {token}"}

    def read(path, headers=None, data=None):
        with opener.open(Request(origin + path, data=data, headers=headers or {}), timeout=30) as response:
            return response.read()

    index = read("/")
    assert b"Sky Watch" in index
    for filename in ("styles.css", "app.js"):
        path = f"/assets/{filename}"
        assert path.encode() in index and read(path)
    try:
        read("/api/v1/demo")
    except HTTPError as exc:
        with exc:
            assert exc.code == 401, exc.code
    else:
        raise RuntimeError("The desktop backend accepted a request without a session")

    demo = json.loads(read("/api/v1/demo", auth))
    assert demo["assessment"]["outdoor_call"] == "ATTENDED IMAGING ONLY"
    assert demo["assessment"]["rain_verification"] == "unavailable"
    assert read(demo["chart_url"], auth).startswith(b"\x89PNG\r\n\x1a\n")
    profile = {
        "schema_version": 1, "site_id": "sydney-smoke", "location": "Ciel synthétique",
        "latitude": -33.87, "longitude": 151.21, "timezone": "Australia/Sydney", "provider_preset": "global",
    }
    headers = auth | {"Origin": origin, "Content-Type": "application/json"}
    result = json.loads(read("/api/v1/sites", headers, json.dumps(profile).encode("utf-8")))
    assert result["profile"] == profile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="Sky Watch Ü ") as directory:
        root = Path(directory)
        site_file = root / "site.json"
        site_file.write_text(json.dumps({
            "schema_version": 1, "site_id": "sydney-proof", "location": "Sydney example",
            "latitude": -33.87, "longitude": 151.21, "timezone": "Australia/Sydney",
            "provider_preset": "global",
        }), encoding="utf-8")
        error_log = root / "backend.log"
        try:
            with error_log.open("w+b") as error, subprocess.Popen([
                str(args.executable.resolve()), "--profiles-dir", str(root / "profiles"),
                "--data-dir", str(root / "data"), "--site", str(site_file),
            ], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=error, text=True, encoding="utf-8") as process:
                try:
                    origin, token = ready_url(process)
                    check_dashboard(origin, token)
                finally:
                    if process.poll() is None:
                        process.stdin.write("stop\n")
                        process.stdin.flush()
                        try:
                            process.wait(timeout=20)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)
                            raise
                if process.returncode != 0:
                    raise RuntimeError(f"The desktop backend exited with status {process.returncode}")
        except Exception:
            print(error_log.read_text(encoding="utf-8", errors="replace"))
            raise
    print("Frozen backend dashboard, offline chart, Unicode profile, and graceful shutdown passed.")


if __name__ == "__main__":
    main()

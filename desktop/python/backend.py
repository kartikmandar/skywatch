"""Serve the existing Sky Watch dashboard for the native desktop shell."""

import argparse
import json
import secrets
import socket
import sys
import threading
from pathlib import Path

import uvicorn

from skywatch_app import service
from skywatch_app.web import create_app


class DesktopServer(uvicorn.Server):
    def __init__(self, config, url):
        super().__init__(config)
        self.url = url

    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if self.started:
            print(f"SKYWATCH_READY {self.url}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profiles-dir", required=True, type=Path)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--site", type=Path)
    args = parser.parse_args()

    if sys.platform == "win32":
        from importlib import import_module

        # Load the chart renderer's NumPy extension before any request worker can import it.
        import_module("skywatch_app.forecast_plot")

    profile_path = args.site or service.user_directory("XDG_CONFIG_HOME", ".config") / "site.json"
    profile = None
    if args.site or profile_path.is_file():
        profile = json.loads(profile_path.read_text(encoding="utf-8-sig"))
        service.validate_profile(profile)

    token = secrets.token_urlsafe(32)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        app = create_app(origin=origin, token=token, profiles_dir=args.profiles_dir,
                         data_dir=args.data_dir, initial_profile=profile)
        config = uvicorn.Config(app, host="127.0.0.1", loop="asyncio", http="h11", ws="none",
                                lifespan="on", proxy_headers=False, access_log=False)
        server = DesktopServer(config, f"{origin}/#session={token}")

        def watch_parent():
            # The shell sends a line on exit. EOF also stops us if the shell crashes.
            sys.stdin.buffer.readline()
            server.should_exit = True

        threading.Thread(target=watch_parent, name="skywatch-desktop-parent", daemon=True).start()
        server.run(sockets=[listener])


if __name__ == "__main__":
    main()

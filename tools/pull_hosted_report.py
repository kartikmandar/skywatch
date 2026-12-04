#!/usr/bin/env python3
"""Copy a site's completed hosted afternoon forecasts into the local review archive."""

import argparse
import base64
import hashlib
import inspect
import json
import os
import re
import subprocess
import tempfile
from datetime import date, datetime
from pathlib import Path

from sync_hosted_reports import ARTIFACTS, RUN_NAME, read_artifact, run_packet


# The image does not include tools/. Use the same packet format as the archive import.
SEND_PROGRAM = """
import base64
import hashlib
import json
import os
import stat
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from skywatch_app.web_store import SiteStore, known_path, run_key
""" + f"\nARTIFACTS = {ARTIFACTS!r}\n" + inspect.getsource(read_artifact) + inspect.getsource(run_packet) + """

try:
    site_id, night = sys.argv[1:]
    data = Path('/data')
    store = SiteStore(known_path(data / 'profiles', 'hosted profile directory'), data)
    profile = store.profile(site_id)
    archive = store.archive(site_id)
    if not night:
        night = (datetime.now(ZoneInfo(profile['timezone'])).date() - timedelta(days=1)).isoformat()
    sys.stdout.buffer.write(night.encode('ascii') + b'\\n')
    for snapshot in sorted(archive.glob(f'{night}_*_report.json')):
        try:
            key = run_key(snapshot.stem)
        except KeyError:
            continue
        if key == (night, 'report'):
            packet = run_packet(snapshot)
            if packet is not None:
                sys.stdout.buffer.write(packet)
except (OSError, KeyError, TypeError, ValueError) as error:
    sys.exit(f'Hosted report read failed: {error}')
"""


def unpack_report(line, night, site_id):
    run_id, files = json.loads(line)
    if not RUN_NAME.fullmatch(run_id) or not run_id.startswith(f"{night}_") or not run_id.endswith("_report"):
        raise ValueError("unexpected report run ID")
    if set(files) not in ({"md", "json"}, {"png", "md", "json"}):
        raise ValueError(f"{run_id}: unexpected or missing artifacts")
    contents = {}
    for extension, (expected, encoded) in files.items():
        content = base64.b64decode(encoded, validate=True)
        if hashlib.sha256(content).hexdigest() != expected:
            raise ValueError(f"{run_id}.{extension}: checksum mismatch")
        contents[extension] = content

    snapshot = json.loads(contents["json"].decode("utf-8"))
    if not isinstance(snapshot, dict) or snapshot.get("night") != night or snapshot.get("mode") != "report":
        raise ValueError(f"{run_id}: snapshot does not match the run ID")
    config = snapshot.get("config")
    if not isinstance(config, dict) or config.get("site_id", "catania") != site_id:
        raise ValueError(f"{run_id}: snapshot does not match the site ID")
    if datetime.fromisoformat(snapshot["generated_utc"]).tzinfo is None:
        raise ValueError(f"{run_id}: forecast has no issue timezone")
    contents["md"].decode("utf-8")
    return run_id, contents


def already_present(target, content):
    try:
        current = read_artifact(target)
    except FileNotFoundError:
        return False
    if current != content:
        raise ValueError(f"{target.name}: local file differs. Both copies were kept.")
    return True


def copy_reports(archive, reports):
    missing = {}
    added = 0
    for run_id, contents in reports.items():
        updates = {}
        for extension in ARTIFACTS:
            if extension in contents:
                target = archive / f"{run_id}.{extension}"
                if not already_present(target, contents[extension]):
                    updates[target] = contents[extension]
        missing.update(updates)
        added += bool(updates)
    if not missing:
        return 0

    archive.mkdir(mode=0o700, parents=True, exist_ok=True)
    if archive.resolve() != archive:
        raise ValueError("--archive must be a local directory without symlinks")
    with tempfile.TemporaryDirectory(prefix=".report-pull-", dir=archive) as directory:
        stage = Path(directory)
        for target, content in missing.items():
            with os.fdopen(os.open(stage / target.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
                file.write(content)
        for target, content in missing.items():
            # ARTIFACTS puts each run's JSON last. link() publishes without replacing any existing path.
            try:
                os.link(stage / target.name, target)
            except FileExistsError:
                if not already_present(target, content):
                    raise
    return added


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container", required=True, help="name or ID of the running Sky Watch container")
    parser.add_argument("--site-id", required=True, help="existing hosted site ID")
    parser.add_argument("--archive", required=True, type=Path, help="local directory used by collect and review")
    parser.add_argument("--night", type=date.fromisoformat, help="observing night as YYYY-MM-DD (default: yesterday at the site)")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", args.container):
        parser.error("--container must be a Docker container name or ID")
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", args.site_id):
        parser.error("--site-id must use lowercase letters, digits and single hyphens")

    requested = args.night.isoformat() if args.night else ""
    command = ["docker", "exec", "--user", "10001:10001", args.container,
               "/opt/skywatch/bin/python", "-c", SEND_PROGRAM, args.site_id, requested]
    try:
        archive = args.archive.absolute()
        if archive.resolve() != archive or (archive.exists() and not archive.is_dir()):
            raise ValueError("--archive must be a local directory without symlinks")
        output = subprocess.run(command, check=True, stdout=subprocess.PIPE, timeout=60).stdout.splitlines()
        if not output:
            raise ValueError("the container did not return an observing night")
        night = date.fromisoformat(output[0].decode("ascii")).isoformat()
        if requested and night != requested:
            raise ValueError("the container returned a different observing night")
        reports = {}
        for line in output[1:]:
            run_id, contents = unpack_report(line, night, args.site_id)
            if run_id in reports:
                raise ValueError(f"{run_id}: duplicate run")
            reports[run_id] = contents
        added = copy_reports(archive, reports)
    except subprocess.CalledProcessError as error:
        parser.exit(1, f"Hosted report pull failed: docker exec exited with status {error.returncode}.\n")
    except subprocess.TimeoutExpired:
        parser.exit(1, "Hosted report pull failed: docker exec exceeded 60 seconds.\n")
    except (OSError, KeyError, ValueError, TypeError, RuntimeError) as error:
        parser.exit(1, f"Hosted report pull failed: {error}\n")
    print(f"Hosted afternoon forecasts for {night}: {added} added or repaired, {len(reports) - added} unchanged.")


if __name__ == "__main__":
    main()

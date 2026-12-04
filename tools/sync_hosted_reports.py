#!/usr/bin/env python3
"""Copy completed forecast runs to an existing hosted Sky Watch site."""

import argparse
import base64
import hashlib
import inspect
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path


RUN_NAME = re.compile(r"\d{4}-\d{2}-\d{2}_\d{8}T\d{6}(?:\.\d{1,6})?Z_(report|bedtime)")
ARTIFACTS = ("png", "md", "json")  # The JSON makes the run discoverable after the other files are in place.


def read_artifact(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"{path.name} must be a regular file, without symlinks")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError(f"{path.name} must be a regular file")
        return file.read()


# The image does not ship this tool. Send the receiver and its shared file reader as fixed code.
RECEIVE_PROGRAM = """
import base64
import hashlib
import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from skywatch_app.web_store import SiteStore, issued_utc, run_key
""" + inspect.getsource(read_artifact) + """

def receive(archive, site_id, packet):
    run_id, files = packet
    night, mode = run_key(run_id)
    if set(files) not in ({'md', 'json'}, {'png', 'md', 'json'}):
        raise ValueError(f'{run_id}: unexpected or missing artifacts')
    contents = {}
    for extension, (expected, encoded) in files.items():
        content = base64.b64decode(encoded, validate=True)
        if hashlib.sha256(content).hexdigest() != expected:
            raise ValueError(f'{run_id}.{extension}: checksum mismatch')
        contents[extension] = content

    snapshot = json.loads(contents['json'].decode('utf-8'))
    if not isinstance(snapshot, dict) or snapshot.get('night') != night or snapshot.get('mode') != mode:
        raise ValueError(f'{run_id}: snapshot does not match the run ID')
    config = snapshot.get('config')
    if not isinstance(config, dict) or config.get('site_id', 'catania') != site_id:
        raise ValueError(f'{run_id}: snapshot does not match the site ID')
    if not all(isinstance(config.get(key), str) for key in ('location', 'timezone')):
        raise ValueError(f'{run_id}: missing report location or timezone')
    issued_utc(snapshot)
    contents['md'].decode('utf-8')

    missing = []
    for extension in ('png', 'md', 'json'):
        if extension not in contents:
            continue
        target = archive / f'{run_id}.{extension}'
        try:
            current = read_artifact(target)
        except FileNotFoundError:
            missing.append((target, contents[extension]))
        else:
            if current != contents[extension]:
                raise ValueError(f'{target.name}: hosted file differs. Both copies were kept.')
    if not missing:
        return False

    archive.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.report-sync-', dir=archive) as directory:
        stage = Path(directory)
        for target, content in missing:
            staged = stage / target.name
            with os.fdopen(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as file:
                file.write(content)
            if hashlib.sha256(read_artifact(staged)).hexdigest() != files[staged.suffix[1:]][0]:
                raise ValueError(f'{target.name}: staged checksum mismatch')
        for target, content in missing:
            try:
                os.link(stage / target.name, target)
            except FileExistsError:
                if read_artifact(target) != content:
                    raise ValueError(f'{target.name}: hosted file differs. Both copies were kept.') from None
    return True


try:
    site_id = sys.argv[1]
    data = Path('/data')
    profiles = data / 'profiles'
    if profiles.resolve() != profiles:
        raise ValueError('The hosted profile directory must not use a symlink')
    store = SiteStore(profiles, data)
    store.profile(site_id)
    archive = store.archive(site_id)
    if archive.resolve() != data / 'sites' / site_id:
        raise ValueError('The hosted archive must not use a symlink')
    updated = unchanged = failed = 0
    for line in sys.stdin.buffer:
        try:
            changed = receive(archive, site_id, json.loads(line))
        except (OSError, KeyError, ValueError, TypeError) as error:
            print(f'Hosted report skipped: {error}', file=sys.stderr)
            failed += 1
        else:
            updated += int(changed)
            unchanged += int(not changed)
    print(f'Hosted report sync: {updated} added or repaired, {unchanged} unchanged, {failed} failed.')
    sys.exit(bool(failed))
except (OSError, KeyError, ValueError, TypeError) as error:
    sys.exit(f'Hosted report sync failed: {error}')
"""


def run_packet(snapshot):
    files = {}
    for extension in ARTIFACTS:
        path = snapshot.with_suffix(f".{extension}")
        try:
            content = read_artifact(path)
        except FileNotFoundError:
            if extension == "png":
                continue
            return None
        files[extension] = (hashlib.sha256(content).hexdigest(), base64.b64encode(content).decode("ascii"))
    return (json.dumps((snapshot.stem, files)) + "\n").encode("ascii")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help="directory containing completed run files")
    parser.add_argument("--site-id", required=True, help="existing hosted site ID")
    parser.add_argument("--container", required=True, help="name or ID of the running Sky Watch container")
    args = parser.parse_args(argv)
    if args.source.is_symlink() or not args.source.is_dir():
        parser.error("--source must be an existing directory, without symlinks")
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", args.site_id):
        parser.error("--site-id must use lowercase letters, digits and single hyphens")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", args.container):
        parser.error("--container must be a Docker container name or ID")
    command = ["docker", "exec", "-i", "--user", "10001:10001", args.container,
               "/opt/skywatch/bin/python", "-c", RECEIVE_PROGRAM, args.site_id]
    failures = 0
    try:
        with subprocess.Popen(command, stdin=subprocess.PIPE) as process:
            with process.stdin:
                for snapshot in sorted(args.source.resolve().glob("*.json")):
                    if not RUN_NAME.fullmatch(snapshot.stem):
                        continue
                    try:
                        packet = run_packet(snapshot)
                    except (OSError, ValueError) as error:
                        print(f"Source report skipped: {error}", file=sys.stderr)
                        failures += 1
                        continue
                    if packet is not None:
                        process.stdin.write(packet)
            if process.wait() or failures:
                parser.exit(1, "Report sync finished with errors.\n")
    except (OSError, ValueError) as error:
        parser.exit(1, f"Report sync failed: {error}\n")


if __name__ == "__main__":
    main()

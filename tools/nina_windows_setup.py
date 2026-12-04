"""Set up and optionally launch Sky Watch's dedicated N.I.N.A. simulator profile."""

import argparse
import csv
import json
import os
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4


PROFILE_ID = "385843fd-0c60-4655-9d09-cabb507cd8b9"
PROFILE_NAME = "Sky Watch N.I.N.A. Rehearsal"
PROFILE_MARKER = "Dedicated simulator profile maintained by the Sky Watch N.I.N.A. rehearsal setup."
PROFILE_NS = "http://schemas.datacontract.org/2004/07/NINA.Profile"
CAMERA_ID = "4C0BBF74-0D95-41F6-AAD8-D6D58668CF2C"
DEFAULT_ENDPOINT = "http://127.0.0.1:14712"
DEFAULT_MONITOR_NAME = "Sky Watch SafetyMonitor"
DEFAULT_NINA_EXE = Path("N.I.N.A. - Nighttime Imaging 'N' Astronomy", "NINA.exe")
SEQUENCE_SOURCE = Path(__file__).with_name("nina_simulator_sequence.json")
MAX_RESPONSE_BYTES = 65536


def monitor_identity(endpoint, device_number):
    url = urlsplit(endpoint)
    if (url.scheme != "http" or url.hostname not in ("127.0.0.1", "localhost")
            or url.username is not None or not url.port or url.path not in ("", "/")
            or "?" in endpoint or "#" in endpoint):
        raise ValueError(f"Use a loopback Alpaca HTTP origin such as {DEFAULT_ENDPOINT}.")
    with closing(HTTPConnection("127.0.0.1", url.port, timeout=5)) as connection:
        connection.request("GET", "/management/v1/configureddevices")
        result = connection.getresponse()
        if result.status != 200:
            raise ValueError(f"Alpaca returned HTTP {result.status} while listing configured devices.")
        body = result.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise ValueError("The Alpaca configured-device list is too large.")
    response = json.loads(body)
    if (not isinstance(response, dict) or type(response.get("ErrorNumber")) is not int
            or response["ErrorNumber"] != 0 or not isinstance(response.get("Value"), list)):
        raise ValueError("Alpaca did not return a successful configured-device list.")
    monitors = [row for row in response["Value"] if isinstance(row, dict)
                and row.get("DeviceType", "") == "SafetyMonitor"
                and type(row.get("DeviceNumber")) is int and row["DeviceNumber"] == device_number]
    if len(monitors) != 1 or not isinstance(monitors[0].get("UniqueID"), str) or not monitors[0]["UniqueID"].strip():
        raise ValueError(f"Expected one Alpaca SafetyMonitor with an ID for device number {device_number}.")
    name = monitors[0].get("DeviceName")
    return monitors[0]["UniqueID"], name if isinstance(name, str) and name.strip() else DEFAULT_MONITOR_NAME


def check_nina_closed():
    tasklist = Path(os.environ["SystemRoot"], "System32", "tasklist.exe")
    result = subprocess.run([str(tasklist), "/FI", "IMAGENAME eq NINA.exe", "/FO", "CSV", "/NH"],
                            capture_output=True, check=True, timeout=10)
    rows = csv.reader(result.stdout.decode("ascii", errors="replace").splitlines())
    if any(row and row[0].casefold() == "nina.exe" for row in rows):
        raise ValueError("Close N.I.N.A. before configuring or launching the rehearsal profile.")


def profile_xml(monitor_id, monitor_name, image_directory, discovery_port):
    # N.I.N.A. 3.2 initializes omitted settings to its defaults, including the
    # simulator's Random source. DataContractSerializer expects sorted members.
    profile = ET.Element("Profile", {"xmlns": PROFILE_NS, "xmlns:i": "http://www.w3.org/2001/XMLSchema-instance"})
    settings = {
        "AlpacaSettings": {"DiscoveryPort": str(discovery_port)},
        "ApplicationSettings": {"LogLevel": "DEBUG"},
        "CameraSettings": {"Id": CAMERA_ID, "LastDeviceName": "N.I.N.A. Simulator Camera"},
        "Description": PROFILE_MARKER,
        "Id": PROFILE_ID,
        "ImageFileSettings": {"FilePath": str(image_directory)},
        "Name": PROFILE_NAME,
        "SafetyMonitorSettings": {"Id": monitor_id, "LastDeviceName": monitor_name},
    }
    for key, value in settings.items():
        if isinstance(value, dict):
            section = ET.SubElement(profile, key, {"i:type": key})
            for name, text in value.items():
                ET.SubElement(section, name).text = text
        else:
            ET.SubElement(profile, key).text = value
    return ET.tostring(profile, encoding="utf-8", xml_declaration=True)


def owned_profile_exists(path):
    if path.is_symlink():
        raise ValueError(f"The rehearsal profile path is a symbolic link: {path}")
    if not path.exists():
        return False
    profile = ET.parse(path).getroot()
    if (profile.tag != f"{{{PROFILE_NS}}}Profile"
            or profile.findtext(f"{{{PROFILE_NS}}}Id") != PROFILE_ID
            or profile.findtext(f"{{{PROFILE_NS}}}Description") != PROFILE_MARKER):
        raise ValueError(f"The rehearsal profile path is occupied by another profile: {path}")
    return True


def write_profile(path, data, *, replace):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".sky-watch-rehearsal-", suffix=".tmp",
                                     delete=False) as handle:
        temp_path = Path(handle.name)
        try:
            handle.write(data)
            handle.close()
            if replace:
                temp_path.replace(path)
            else:
                # Create the profile without overwriting a file that arrived meanwhile.
                os.link(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)


def configure(local_app_data, monitor_id, monitor_name, *, discovery_port, launch, nina_exe):
    profile_path = local_app_data / "NINA" / "Profiles" / f"{PROFILE_ID}.profile"
    rehearsal_dir = local_app_data / "SkyWatch" / "NINA Rehearsal"
    sequence_path = rehearsal_dir / SEQUENCE_SOURCE.name
    image_directory = rehearsal_dir / "Images"
    if not SEQUENCE_SOURCE.is_file():
        raise ValueError(f"Keep {SEQUENCE_SOURCE.name} beside the setup script.")
    if launch and not nina_exe.is_file():
        raise ValueError("N.I.N.A. was not found. Set --nina-exe to the installed NINA.exe path.")
    replace = owned_profile_exists(profile_path)
    if launch:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        image_directory /= f"{stamp}-{uuid4().hex[:8]}"

    profile_path.parent.mkdir(parents=True, exist_ok=True)
    image_directory.mkdir(parents=True, exist_ok=True)
    if not sequence_path.exists() or not SEQUENCE_SOURCE.samefile(sequence_path):
        shutil.copyfile(SEQUENCE_SOURCE, sequence_path)
    write_profile(profile_path, profile_xml(monitor_id, monitor_name, image_directory, discovery_port), replace=replace)

    process_id = None
    if launch:
        nina_exe = nina_exe.resolve()
        process_id = subprocess.Popen([str(nina_exe), "--profileid", PROFILE_ID, "--sequencefile", str(sequence_path),
                                       "--runsequence", "--exitaftersequence"], cwd=nina_exe.parent,
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid
    return {"ProfileId": PROFILE_ID, "ProfilePath": str(profile_path), "ImageDirectory": str(image_directory),
            "SequencePath": str(sequence_path), "SafetyMonitorId": monitor_id, "ProcessId": process_id}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--alpaca-endpoint", help=f"Local rehearsal relay origin (default {DEFAULT_ENDPOINT})")
    source.add_argument("--safety-monitor-id", help="Known native Alpaca device ID or registered ASCOM ProgID")
    parser.add_argument("--device-number", type=int, default=0, help="Alpaca device number (default 0)")
    parser.add_argument("--discovery-port", type=int, default=32227, help="Alpaca discovery port (default 32227)")
    parser.add_argument("--launch", action="store_true", help="Start N.I.N.A. with the simulator sequence")
    parser.add_argument("--nina-exe", type=Path, help="Path to the installed NINA.exe")
    args = parser.parse_args(argv)
    if os.name != "nt":
        parser.error("Run this setup on Windows as the user who runs N.I.N.A.")
    if not (0 <= args.device_number <= 2147483647 and 1 <= args.discovery_port <= 65535):
        parser.error("Check the Alpaca device number and discovery port.")
    try:
        check_nina_closed()
        if args.safety_monitor_id is None:
            monitor_id, monitor_name = monitor_identity(args.alpaca_endpoint or DEFAULT_ENDPOINT, args.device_number)
        else:
            monitor_id, monitor_name = args.safety_monitor_id.strip(), DEFAULT_MONITOR_NAME
            if not monitor_id:
                raise ValueError("The rehearsal safety monitor needs a nonempty ID.")
        data = configure(Path(os.environ["LOCALAPPDATA"]), monitor_id, monitor_name,
                         discovery_port=args.discovery_port, launch=args.launch,
                         nina_exe=args.nina_exe or Path(os.environ["ProgramFiles"]) / DEFAULT_NINA_EXE)
    except (HTTPException, KeyError, OSError, subprocess.SubprocessError, ValueError, ET.ParseError) as error:
        parser.error(str(error))
    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()

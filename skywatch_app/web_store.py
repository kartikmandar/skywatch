"""Local site profiles and completed forecast artifacts for the browser."""

import json
import re
from copy import deepcopy
from datetime import UTC, date, datetime
from pathlib import Path
from threading import Lock

from . import framing, history, service

SITE_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
RUN_ID = re.compile(r"(\d{4}-\d{2}-\d{2})_(\d{8}T\d{6}(?:\.\d{1,6})?Z)_(report|bedtime)")
MAX_RIG_PRESETS = 12


def valid_site_id(site_id):
    if not isinstance(site_id, str) or not SITE_ID.fullmatch(site_id):
        raise ValueError("site_id must use lowercase letters, digits and single hyphens")
    return site_id


def validate_profile(profile):
    try:
        return service.validate_profile(profile)
    except (TypeError, KeyError) as exc:
        raise ValueError(f"invalid site profile: {exc}") from exc


def validate_rig_presets(presets):
    if not isinstance(presets, list) or len(presets) > MAX_RIG_PRESETS:
        raise ValueError(f"rig_presets must contain at most {MAX_RIG_PRESETS} rig presets")
    normalized = []
    names = set()
    for preset in presets:
        name = preset.get("name") if isinstance(preset, dict) else None
        if not isinstance(name, str) or not name.isprintable() or not 1 <= len(name.strip()) <= 64:
            raise ValueError("Rig preset names must contain 1–64 printable characters.")
        name = name.strip()
        key = name.casefold()
        if key in names:
            raise ValueError("Rig preset names must be distinct.")
        names.add(key)
        framing.Rig.from_config({"rig": preset.get("rig")})
        normalized.append(preset | {"name": name})
    return normalized


def changed_profile_field(profile, previous, key):
    return key in profile and (key not in previous
                               or json.dumps(profile[key], sort_keys=True) != json.dumps(previous[key], sort_keys=True))


def run_key(run_id):
    if not isinstance(run_id, str) or not (parts := RUN_ID.fullmatch(run_id)):
        raise KeyError(run_id)
    night, issued, mode = parts.groups()
    try:
        date.fromisoformat(night)
        datetime.strptime(issued, "%Y%m%dT%H%M%S.%fZ" if "." in issued else "%Y%m%dT%H%M%SZ")
    except ValueError as exc:
        raise KeyError(run_id) from exc
    return night, mode


def known_path(path, key):
    """Keep the caller's archive and artifact identity when resolving a path."""
    try:
        if path.resolve() == path:
            return path
    except (OSError, RuntimeError):
        pass
    raise KeyError(key)


def issued_utc(snapshot):
    when = datetime.fromisoformat(snapshot["generated_utc"])
    if when.tzinfo is None:
        raise ValueError("forecast has no issue timezone")
    return when.astimezone(UTC)


class SiteStore:
    def __init__(self, profiles_dir: Path, data_dir: Path, initial_profile: dict | None = None):
        self.profiles_dir = profiles_dir.resolve()
        self.data_dir = data_dir.resolve()
        self.initial_profile = deepcopy(initial_profile)
        self.initial_id = validate_profile(self.initial_profile)["site_id"] if self.initial_profile is not None else None
        self._profile_lock = Lock()

    def _profile_path(self, site_id):
        return known_path(self.profiles_dir / f"{valid_site_id(site_id)}.json", site_id)

    def profiles(self):
        ids = {file.stem for file in self.profiles_dir.glob("*.json") if SITE_ID.fullmatch(file.stem)}
        if self.initial_id is not None:
            ids.add(self.initial_id)
        profiles = []
        for site_id in sorted(ids):
            try:
                profile = self.profile(site_id)
            except (KeyError, ValueError, OSError):
                continue
            profiles.append({"site_id": site_id, "location": profile["location"], "timezone": profile["timezone"],
                             "provider_preset": profile["provider_preset"]})
        return profiles

    def profile(self, site_id):
        path = self._profile_path(site_id)
        if path.is_file():
            profile = history.read_json(path)
            if validate_profile(profile)["site_id"] != site_id:
                raise ValueError("managed profile site_id must match its filename")
            return profile
        if site_id == self.initial_id:
            return deepcopy(self.initial_profile)
        raise KeyError(site_id)

    def save(self, profile, site_id=None):
        new_id = validate_profile(profile)["site_id"]
        create = site_id is None
        if not create and valid_site_id(site_id) != new_id:
            raise ValueError("site_id cannot be changed")
        with self._profile_lock:
            path = self._profile_path(new_id)
            if create:
                if path.exists() or new_id == self.initial_id:
                    raise FileExistsError(new_id)
                previous = {}
            else:
                previous = self.profile(new_id)
            # Only validate edited rig settings so unrelated edits can preserve older profile data.
            if changed_profile_field(profile, previous, "rig"):
                framing.Rig.from_config(profile)
            if changed_profile_field(profile, previous, "rig_presets"):
                profile = profile | {"rig_presets": validate_rig_presets(profile["rig_presets"])}
            self.profiles_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            history.write_json(path, profile)
        return deepcopy(profile)

    def archive(self, site_id):
        path = self.data_dir / "sites" / valid_site_id(site_id)
        return known_path(path, site_id)

    def _completed_run(self, archive, site_id, run_id):
        night, mode = run_key(run_id)
        path = known_path(archive / (run_id + ".json"), run_id)
        report = known_path(path.with_suffix(".md"), run_id)
        if not path.is_file() or not report.is_file():
            raise KeyError(run_id)
        try:
            snapshot = history.read_json(path)
            if not isinstance(snapshot, dict) or snapshot.get("night") != night or snapshot.get("mode") != mode:
                raise ValueError("forecast metadata does not match the run ID")
            config = snapshot.get("config")
            if isinstance(config, dict) and config.get("site_id", site_id) != site_id:
                raise ValueError("forecast belongs to a different site")
            issued_utc(snapshot)
        except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
            raise KeyError(run_id) from exc
        return snapshot, report

    def runs(self, site_id):
        self.profile(site_id)
        archive = self.archive(site_id)
        summaries = []
        for path in archive.glob("*.json"):
            try:
                snapshot, report = self._completed_run(archive, site_id, path.stem)
            except KeyError:
                continue
            assessment = snapshot.get("assessment")
            verdict = assessment.get("outdoor_call") if isinstance(assessment, dict) else None
            if not isinstance(verdict, str):
                try:
                    verdict = next((line.split("**")[1].rstrip(".") for line in report.read_text(encoding="utf-8").splitlines()
                                    if line.startswith("**") and line.count("**") >= 2), None)
                except (OSError, UnicodeError):
                    verdict = None
            summaries.append({
                "id": path.stem, "mode": snapshot["mode"], "night": snapshot["night"],
                "generated_utc": issued_utc(snapshot).isoformat(), "outdoor_call": verdict,
            })
        return sorted(summaries, key=lambda row: (row["generated_utc"], row["id"]), reverse=True)

    def run(self, site_id, run_id):
        self.profile(site_id)
        archive = self.archive(site_id)
        snapshot, report = self._completed_run(archive, site_id, run_id)
        chart = report.with_suffix(".png")
        try:
            markdown = report.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise KeyError(run_id) from exc
        try:
            chart_available = known_path(chart, run_id).is_file()
        except KeyError:
            chart_available = False
        return snapshot, markdown, chart_available

    def artifact(self, site_id, run_id, extension):
        self.profile(site_id)
        if extension not in ("md", "png"):
            raise KeyError(extension)
        _, report = self._completed_run(self.archive(site_id), site_id, run_id)
        output = known_path(report.with_suffix(f".{extension}"), run_id)
        if not output.is_file():
            raise KeyError(run_id)
        return output

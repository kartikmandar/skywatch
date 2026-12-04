#!/usr/bin/env python3
"""Generate the afternoon report or refresh the plan at the roof."""

import argparse
import json
import sys
from datetime import UTC, date, datetime, timedelta
from io import TextIOWrapper
from pathlib import Path
from zoneinfo import ZoneInfo

from . import (advisories, allsky, calibration, capture, framing, history, horizons, imaging,
               observations, observatory, satellite, service, sources, weekly)
from .providers import get_data
from .service import archive_root, load_config, make_report, outdoor_call, radar_review, radar_summary


def main(argv=None, *, source_dir=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    site = argparse.ArgumentParser(add_help=False)
    site.add_argument("--site", "--config", type=Path, metavar="PATH", help="load a JSON site profile")
    site.add_argument("--data-dir", type=Path, metavar="PATH", help="root directory for per-site archives")
    dashboard = argparse.ArgumentParser(add_help=False, parents=[site])
    dashboard.add_argument("--profiles-dir", type=Path, metavar="DIR", help="directory for saved site profiles")
    web = modes.add_parser("web", parents=[dashboard], help="open the local browser dashboard")
    web.add_argument("--no-browser", action="store_true", help="print the local address without opening the browser")
    hosted = modes.add_parser("serve", parents=[dashboard], help="run the dashboard behind Tailscale Serve")
    hosted.add_argument("--origin", help="HTTPS Tailscale Serve origin (or SKYWATCH_ORIGIN)")
    hosted.add_argument("--tailscale-users", metavar="USER[,USER...]",
                        help="allowed Tailscale logins (or SKYWATCH_TAILSCALE_USERS)")
    hosted.add_argument("--bind", default="127.0.0.1", metavar="ADDRESS",
                        help="backend address kept private to Tailscale Serve (default 127.0.0.1)")
    hosted.add_argument("--port", type=int, default=8080, help="backend port (default 8080)")
    forecast = argparse.ArgumentParser(add_help=False, parents=[site])
    forecast.add_argument("--retrieve", metavar="HH:MM", help="local retrieval time on the following morning")
    forecast.add_argument("--rain-limit", type=float, metavar="PERCENT", help="override the maximum ensemble chance for this run")
    forecast.add_argument("--target", action="append", default=[], metavar="NAME",
                        help="plan for a specific target by catalog ID or name. Repeat to compare targets")
    imaging.add_coordinate_argument(forecast)
    forecast.add_argument("--directional-cloud", action="store_true", help="show experimental cloud estimates along one target")
    forecast.add_argument("--sky-quality", action="store_true", help="show optional seeing, transparency and aerosol forecasts")
    forecast.add_argument("--checks", choices=("pending", "clear", "unsafe"), default="pending",
                        help="bedtime only, record your manual radar loop, lightning, IR, Sicily and Etna review")
    forecast.add_argument("--can-retrieve", action="store_true", help="someone can retrieve the scope if an alert arrives")
    modes.add_parser("report", parents=[forecast], help="run the afternoon forecast")
    modes.add_parser("bedtime", parents=[forecast], help="refresh the forecast and live checks")
    horizons.add_parser(modes)
    framing.add_parser(modes, site)
    weekly.add_parser(modes, site)
    capture.add_parser(modes, site)
    observatory.add_parser(modes, site)
    camera = modes.add_parser("allsky", help="publish an onsite all-sky image")
    camera_commands = camera.add_subparsers(dest="camera_command", required=True)
    ingest = camera_commands.add_parser("ingest", parents=[site], help="publish the latest local JPEG")
    ingest.add_argument("image", type=Path, help="JPEG from the onsite camera")
    ingest.add_argument("--captured-utc", required=True, help="capture timestamp with a UTC offset")
    ingest.set_defaults(retrieve=None, rain_limit=None)
    demo = modes.add_parser("demo", help="print a sample report using offline synthetic weather")
    demo.add_argument("--output-dir", type=Path, metavar="DIR", help="also save the sample report and chart")
    modes.add_parser("example-profile", help="print an example JSON site profile")

    observe = modes.add_parser("observe", parents=[site], help="record what happened overnight")
    collect = modes.add_parser("collect", parents=[site], help="archive overnight gauge, satellite, and airport observations")
    review = modes.add_parser("review", parents=[site], help="compare saved forecasts with local observations")
    cloud_skill = modes.add_parser("cloud-skill", parents=[site], help="compare archived cloud forecasts with observations")
    cloud_skill.add_argument("--days", type=int, default=14, help="number of observing nights to inspect")
    for command in (observe, collect, review, cloud_skill):
        command.set_defaults(retrieve=None, rain_limit=None)
        command.add_argument("--night", type=date.fromisoformat, metavar="YYYY-MM-DD",
                             help="local date the session started (default yesterday)")
    for field, choices in history.OBSERVATION_FIELDS.items():
        tip = "use dry only if the full exposure was monitored" if field == "rain" else None
        observe.add_argument(f"--{field}", choices=choices, help=tip)
    observe.add_argument("--notes", help="add observed timings, alerts or imaging details")
    review.add_argument("--days", type=int, default=1, help="look back this many nights, ending at --night")
    review.add_argument("--pending", action="store_true", help="show only nights with runs and no observation")

    args = parser.parse_args(argv)
    if args.mode in ("web", "serve"):
        from . import web

        try:
            launcher = web.launch if args.mode == "web" else web.serve
            return launcher(args, source_dir=source_dir)
        except (OSError, ValueError, TypeError) as exc:
            parser.error(str(exc))
    if args.mode == "demo":
        from . import demo_replay

        demo_replay.main(args.output_dir)
        return
    if args.mode == "example-profile":
        from .demo_replay import SYDNEY_PROFILE

        print(SYDNEY_PROFILE.read_text(encoding="utf-8"), end="")
        return
    if args.mode == "report" and (args.checks != "pending" or args.can_retrieve):
        parser.error("live check flags apply to the bedtime refresh")
    try:
        if args.mode == "observatory" and args.observatory_command == "rehearse":
            return observatory.rehearse(v3=args.v3)
        if args.mode == "horizon":
            return horizons.run(args, load_config=lambda request: load_config(request, source_dir=source_dir))
        if args.mode == "frame":
            config = load_config(args, source_dir=source_dir) if args.site is not None or args.rig is None else {}
            return framing.run(args, config)
        config = load_config(args, source_dir=source_dir)
        if args.mode in ("capture", "plan"):
            return capture.run(args, config, archive_root(args, config, source_dir=source_dir))
        if args.mode == "observatory":
            return observatory.run(args, config, archive_root(args, config, source_dir=source_dir))
        if args.mode == "allsky":
            frame = allsky.ingest(archive_root(args, config, source_dir=source_dir), config["site_id"],
                                  args.image, args.captured_utc)
            print(json.dumps(frame))
            return
        targets = imaging.select_targets(getattr(args, "target", ()), getattr(args, "coordinates", ()))
        if getattr(args, "directional_cloud", False):
            if len(targets) != 1:
                parser.error("--directional-cloud requires exactly one --target or --coordinates")
            advisories.observer_elevation(config)
        if args.mode == "week":
            if args.target_only and len(args.target) + len(args.coordinates) != 1:
                parser.error("--target-only requires one --target or --coordinates")
            return weekly.run(args, config, targets, datetime.now(UTC), selected_target=targets[0] if args.target_only else None)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.error(str(exc))
    archive = archive_root(args, config, source_dir=source_dir)
    if args.mode in ("observe", "collect", "review", "cloud-skill"):
        initial = datetime.now(UTC)
        zone = ZoneInfo(config["timezone"])
        today = initial.astimezone(zone).date()
        night = args.night or today - timedelta(days=1)
        if night > today:
            parser.error("night must be today or earlier")
        if args.mode == "observe":
            fields = {field: getattr(args, field) for field in history.OBSERVATION_FIELDS if getattr(args, field) is not None}
            notes = args.notes.strip() if args.notes else ""
            if not fields and not notes:
                parser.error("provide at least one observation field or a note")
            path = history.record_observation(archive, night, initial, fields, notes)
            print(f"Saved observation for the night of {night:%d %b %Y} to {path}")
        elif args.mode == "collect":
            if not sources.uses_local_weather(config):
                print("No nearby observation sources are configured for this site.")
                return
            path = history.record_nearby(archive, night, initial, config)
            snapshot, _ = history.nearby_snapshot(archive, night)
            start, end = (datetime.fromisoformat(snapshot[key]) for key in ("start", "end"))
            print(f"Saved nearby observations for the night of {night:%d %b %Y} to {path}")
            print(observations.describe(snapshot, start, end, zone))
            print(satellite.describe(snapshot, start, end, zone))
        else:
            if not 1 <= args.days <= 366:
                parser.error("days must be between 1 and 366")
            if args.mode == "cloud-skill":
                print(calibration.render(archive, night, args.days, config), end="")
            else:
                print(history.review(archive, night, args.days, zone, args.pending), end="")
        return

    result = service.run_report(
        config, archive, mode=args.mode, targets=targets, target_names=args.target,
        coordinates=args.coordinates, checks=args.checks, can_retrieve=args.can_retrieve,
        directional_cloud=args.directional_cloud, sky_quality=args.sky_quality,
        clock=lambda: datetime.now(UTC), provider=get_data,
    )
    print(result.markdown, end="")


def entrypoint(*, source_dir=None):
    if sys.platform == "win32" and isinstance(sys.stdout, TextIOWrapper) and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    return main(source_dir=source_dir)


if __name__ == "__main__":
    sys.exit(entrypoint())

"""Import, export, and preview site skyline profiles without network access."""

import json
from itertools import pairwise
from math import isfinite
from pathlib import Path

from . import imaging
from .history import atomic_write


def parse_hrz(text):
    """Read azimuth/altitude pairs and collapse identical duplicate samples."""
    points = {}
    for line_number, line in enumerate(text.splitlines(), start=1):
        fields = line.split("#", 1)[0].split(";", 1)[0].split()
        if not fields:
            continue
        try:
            azimuth, altitude = map(float, fields)
        except ValueError as exc:
            raise ValueError(f"line {line_number}: expected two numbers, azimuth and altitude") from exc
        if not (isfinite(azimuth) and isfinite(altitude) and 0 <= azimuth <= 360 and -90 <= altitude <= 90):
            raise ValueError(f"line {line_number}: expected finite azimuth in [0°, 360°] and altitude in [-90°, 90°]")
        azimuth %= 360
        if azimuth in points and points[azimuth] != altitude:
            raise ValueError(f"line {line_number}: conflicting altitudes at azimuth {azimuth:g}°")
        points[azimuth] = altitude
    if len(points) < 2:
        raise ValueError("horizon file needs at least two distinct azimuths")
    return [[azimuth, altitude] for azimuth, altitude in sorted(points.items())]


def format_hrz(skyline):
    """Export the measured lower skyline with equal north endpoints."""
    if not skyline:
        raise ValueError("site profile has no lower skyline to export")
    north = imaging.skyline_altitude(0, skyline)
    rows = [(0, north)]
    rows.extend((azimuth, altitude) for azimuth, altitude in skyline if azimuth > 0)
    rows.append((360, north))
    return "# Azimuth Altitude (degrees from true north)\n" + "".join(
        f"{azimuth} {altitude}\n" for azimuth, altitude in rows
    )


def preview_curves(config):
    skyline = imaging.skyline_samples(config)
    ceiling = imaging.skyline_samples(config, key="skyline_ceiling")
    floor = config["target_min_altitude_deg"]
    margin = config.get("skyline_margin_deg", 0)
    azimuths = {0, 360}
    azimuths.update(azimuth for azimuth, _ in skyline + ceiling)
    if skyline:
        # Add each point where the measured skyline plus margin crosses the flat floor.
        measured = [(az, imaging.skyline_altitude(az, skyline) + margin) for az in sorted(azimuths)]
        for (start, low), (end, high) in pairwise(measured):
            if min(low, high) < floor < max(low, high):
                azimuths.add(start + (end - start) * (floor - low) / (high - low))
    azimuths = sorted(azimuths)
    lower = [imaging.minimum_altitude(az, floor, skyline, margin) for az in azimuths]
    upper = [imaging.skyline_altitude(az, ceiling) if ceiling else 90 for az in azimuths]
    return azimuths, lower, upper


def render_preview(config, output):
    extension = output.suffix.lower()
    if extension not in (".png", ".svg"):
        raise ValueError("horizon preview output must end in .png or .svg")

    from matplotlib.figure import Figure

    azimuth, lower, upper = preview_curves(config)
    figure = Figure(figsize=(10, 4), layout="constrained")
    axis = figure.subplots()
    axis.set(title="Skyline planning limits", xlabel="Azimuth clockwise from true north (degrees)",
             ylabel="Altitude (degrees)", xlim=(0, 360), xticks=range(0, 361, 45),
             ylim=(min(-5, min(lower) - 5, min(upper) - 5), max(95, max(lower) + 5)))
    axis.grid(alpha=.22)
    axis.plot(azimuth, lower, color="#8f411c", label="Lower planning limit")
    if config.get("skyline_ceiling"):
        axis.plot(azimuth, upper, color="#614c96", label="Upper planning limit")
    axis.fill_between(azimuth, lower, upper, where=[low <= high for low, high in zip(lower, upper)],
                      interpolate=True, color="#176b83", alpha=.17, label="Skyline permits")
    axis.legend(loc="best")
    figure.savefig(output, format=extension[1:], dpi=155)


def add_parser(modes):
    parser = modes.add_parser("horizon", help="import, export, or preview a site skyline")
    parser.set_defaults(retrieve=None, rain_limit=None)
    actions = parser.add_subparsers(dest="horizon_mode", required=True)
    importer = actions.add_parser("import", help="print a JSON skyline from a .hrz file")
    importer.add_argument("input", type=Path, help="azimuth/altitude pairs in a .hrz file")
    exporter = actions.add_parser("export", help="write the measured lower skyline to a .hrz file")
    exporter.add_argument("--site", type=Path, required=True, help="site profile JSON")
    exporter.add_argument("output", type=Path, help="output .hrz file for the measured lower skyline")
    previewer = actions.add_parser("preview", help="plot the effective lower and optional upper limits")
    previewer.add_argument("--site", type=Path, required=True, help="site profile JSON")
    previewer.add_argument("output", type=Path, help="output .png or .svg preview")


def run(args, *, load_config):
    if args.horizon_mode == "import":
        print(json.dumps({"skyline": parse_hrz(args.input.read_text(encoding="utf-8-sig"))}, indent=2))
        return

    if args.site.resolve() == args.output.resolve():
        raise ValueError("horizon output must be different from the site profile")
    config = load_config(args)
    if args.horizon_mode == "export":
        atomic_write(args.output, format_hrz(imaging.skyline_samples(config)))
    else:
        render_preview(config, args.output)
    print(f"Wrote {args.output}")

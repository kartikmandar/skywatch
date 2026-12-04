"""Geometry and optional survey links for framing a fixed target."""

import json
import re
from dataclasses import dataclass
from math import atan, cos, degrees, isfinite, radians, sin
from pathlib import Path
from sys import float_info
from urllib.parse import urlencode

from . import imaging

HIPS2FITS = "https://alasky.cds.unistra.fr/hips-image-services/hips2fits"
DSS2 = "CDS/P/DSS2/color"
DSS2_CREDIT = "Digitized Sky Survey (STScI/NASA), color composition and HiPS by CDS"
DSS2_DOI = "https://doi.org/10.26093/cds/aladin/ht9n-7r"
DSS2_RIGHTS = "https://archive.stsci.edu/dss/copyright.html"


def normalized_position_angle(angle):
    if type(angle) not in (int, float) or not -float_info.max <= angle <= float_info.max:
        raise ValueError("position angle must be a finite number")
    return angle % 360.0


@dataclass(frozen=True)
class Rig:
    focal_length_mm: float
    sensor_width_mm: float
    sensor_height_mm: float
    pixel_size_um: float | None = None
    position_angle_deg: float = 0.0

    @classmethod
    def from_config(cls, config):
        geometry = config.get("rig", config)
        if not isinstance(geometry, dict):
            raise ValueError("rig must be a JSON object")
        required = ("focal_length_mm", "sensor_width_mm", "sensor_height_mm")
        missing = [key for key in required if key not in geometry]
        if missing:
            raise ValueError(f"rig is missing {', '.join(missing)}. Set rig geometry or pass --rig PATH")
        fields = required + (("pixel_size_um",) if "pixel_size_um" in geometry else ())
        for key in fields:
            value = geometry[key]
            if type(value) not in (int, float) or not 0 < value <= float_info.max:
                raise ValueError(f"rig {key} must be a positive finite number")
        angle = normalized_position_angle(geometry.get("position_angle_deg", 0.0))
        return cls(**{key: geometry[key] for key in fields}, position_angle_deg=angle)


def angular_span(sensor_mm, focal_length_mm):
    """Full angular extent along one axis of a rectilinear sensor."""
    return degrees(2 * atan(sensor_mm / focal_length_mm / 2))


def survey_preview(ra, dec, tangent_width, tangent_height, position_angle):
    """Build a rectilinear preview query with the image-up axis at the requested PA."""
    longest = max(tangent_width, tangent_height)
    width = max(1, round(1024 * (tangent_width / longest)))
    height = max(1, round(1024 * (tangent_height / longest)))
    scale_x = degrees(tangent_width / width)
    scale_y = degrees(tangent_height / height)
    angle = radians(position_angle)
    wcs = {
        "NAXIS": 2, "NAXIS1": width, "NAXIS2": height,
        "CTYPE1": "RA---TAN", "CTYPE2": "DEC--TAN", "RADESYS": "FK5", "EQUINOX": 2000.0,
        "CUNIT1": "deg", "CUNIT2": "deg", "CRVAL1": ra, "CRVAL2": dec,
        "CRPIX1": (width + 1) / 2, "CRPIX2": (height + 1) / 2,
        # At PA=0 north is up and east is left, as in a conventional sky chart.
        "CD1_1": -scale_x * cos(angle), "CD1_2": scale_y * sin(angle),
        "CD2_1": scale_x * sin(angle), "CD2_2": scale_y * cos(angle),
    }
    query = urlencode({
        "hips": DSS2, "format": "jpg", "width": width, "height": height,
        "wcs": json.dumps(wcs, separators=(",", ":"), allow_nan=False),
    })
    return {
        "url": f"{HIPS2FITS}?{query}", "service": "CDS HiPS2FITS",
        "survey": DSS2, "credit": DSS2_CREDIT, "survey_doi": DSS2_DOI, "rights_url": DSS2_RIGHTS,
    }


def frame(target, rig, *, position_angle=None, mosaic=(1, 1), overlap=10.0, preview=False):
    position_angle = normalized_position_angle(rig.position_angle_deg if position_angle is None else position_angle)
    if not 0 <= overlap < 100:
        raise ValueError("overlap must be at least 0 and below 100 percent")
    columns, rows = mosaic
    if not all(type(count) is int and 0 < count <= float_info.max for count in (columns, rows)):
        raise ValueError("mosaic columns and rows must be positive integers")

    ra, dec = target.coordinates_degrees()
    fraction = 1 - overlap / 100
    mosaic_width_mm = rig.sensor_width_mm * (1 + (columns - 1) * fraction)
    mosaic_height_mm = rig.sensor_height_mm * (1 + (rows - 1) * fraction)
    tangent_width = mosaic_width_mm / rig.focal_length_mm
    tangent_height = mosaic_height_mm / rig.focal_length_mm
    if not all(isfinite(value) and value > 0 for value in (tangent_width, tangent_height)):
        raise ValueError("mosaic dimensions are outside the representable range for this focal length")

    result = {
        "schema_version": 1,
        "target": {
            "label": target.label, "ra_deg": ra, "dec_deg": dec, "epoch": "J2000",
            "type": "emission" if target.emission else "broadband",
        },
        "rig": {
            "focal_length_mm": rig.focal_length_mm, "sensor_width_mm": rig.sensor_width_mm,
            "sensor_height_mm": rig.sensor_height_mm, "pixel_size_um": rig.pixel_size_um,
        },
        "position_angle_deg": position_angle,
        "single_frame": {
            "width_deg": angular_span(rig.sensor_width_mm, rig.focal_length_mm),
            "height_deg": angular_span(rig.sensor_height_mm, rig.focal_length_mm),
            "pixel_scale_arcsec": None,
        },
        "mosaic": {
            "columns": columns, "rows": rows, "overlap_pct": overlap,
            "width_deg": angular_span(mosaic_width_mm, rig.focal_length_mm),
            "height_deg": angular_span(mosaic_height_mm, rig.focal_length_mm),
            "projection": "tangent plane",
        },
    }
    if rig.pixel_size_um is not None:
        pixel_scale = degrees(rig.pixel_size_um / 1000 / rig.focal_length_mm) * 3600
        if not isfinite(pixel_scale) or pixel_scale <= 0:
            raise ValueError("pixel scale is outside the representable range for this focal length")
        result["single_frame"]["pixel_scale_arcsec"] = pixel_scale
    if preview:
        result["preview"] = survey_preview(ra, dec, tangent_width, tangent_height, position_angle)
    return result


def markdown(result):
    target, rig, mosaic = result["target"], result["rig"], result["mosaic"]
    label = re.sub(r"([\\`*_{}\[\]<>#!|])", r"\\\1", target["label"])
    panel = result["single_frame"]
    lines = [
        f"# Framing {label}",
        "",
        f"J2000 center at RA {target['ra_deg']:.6f}°, Dec {target['dec_deg']:+.6f}°. "
        f"Image up is {result['position_angle_deg']:.2f}° east of north.",
        "",
        f"- Rig uses a {rig['focal_length_mm']:g} mm focal length and a "
        f"{rig['sensor_width_mm']:g} × {rig['sensor_height_mm']:g} mm sensor.",
        f"- Single frame covers {panel['width_deg']:.4f}° × {panel['height_deg']:.4f}°.",
    ]
    if panel["pixel_scale_arcsec"] is not None:
        lines.append(f"- Pixel scale at field center is {panel['pixel_scale_arcsec']:.3f} arcsec/pixel.")
    if mosaic["columns"] * mosaic["rows"] > 1:
        lines.append(
            f"- The {mosaic['columns']} × {mosaic['rows']} mosaic covers approximately "
            f"{mosaic['width_deg']:.4f}° × {mosaic['height_deg']:.4f}° "
            f"with {mosaic['overlap_pct']:g}% overlap in the tangent plane."
        )
    if preview := result.get("preview"):
        lines.extend([
            "",
            f"[Open the DSS2 survey preview]({preview['url']}) via CDS HiPS2FITS. "
            f"{preview['credit']}. [Survey DOI]({preview['survey_doi']}) · [Image rights]({preview['rights_url']})",
        ])
    return "\n".join(lines)


def add_parser(modes, site):
    parser = modes.add_parser("frame", parents=[site], help="calculate camera and mosaic framing")
    parser.set_defaults(retrieve=None, rain_limit=None)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--target", metavar="NAME", help="fixed target catalog ID or name")
    target.add_argument("--coordinates", metavar="NAME,RA,DEC[,TYPE]", help="custom fixed target in J2000")
    parser.add_argument("--rig", type=Path, metavar="PATH", help="load rig geometry from a JSON file")
    parser.add_argument("--position-angle", type=float, metavar="DEG",
                        help="image up east of north, overriding the rig's angle")
    parser.add_argument("--mosaic", nargs=2, type=int, default=(1, 1), metavar=("COLUMNS", "ROWS"),
                        help="tile grid size")
    parser.add_argument("--overlap", type=float, default=10, metavar="PERCENT", help="overlap between tiles")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown", help="output format")
    parser.add_argument("--preview", action="store_true", help="include an optional CDS survey image link")


def run(args, config):
    if args.target is not None:
        target, = imaging.select_targets([args.target])
    else:
        target = imaging.parse_coordinates(args.coordinates)
    if args.rig is not None:
        config = json.loads(args.rig.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError(f"{args.rig} must contain a JSON object")
    rig = Rig.from_config(config)
    result = frame(target, rig, position_angle=args.position_angle, mosaic=args.mosaic,
                   overlap=args.overlap, preview=args.preview)
    print(json.dumps(result, indent=2, allow_nan=False) if args.format == "json" else markdown(result))

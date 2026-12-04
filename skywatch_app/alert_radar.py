"""Read the newest DPC surface-rain estimate for a live alert."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib import import_module

from . import planning, radar, sources


@dataclass(frozen=True)
class RainDetection:
    observed_at: datetime
    expires_at: datetime
    nearest_rain_km: float
    radius_km: float
    source: str = "dpc"


def detect_rain(config: dict, now: datetime | None = None) -> RainDetection | None:
    """Return a fresh positive radar estimate. None carries no clearance information."""
    if now is not None and now.utcoffset() is None:
        return None

    try:
        if not sources.uses_local_weather(config):
            return None
        radius = config["radar_radius_km"]
        max_age = config["radar_max_age_minutes"]
        if not planning.valid(radius) or radius <= 0 or not planning.valid(max_age) or max_age <= 0:
            return None

        import_module("rasterio")
        stamp = sources.latest_radar("SRI")
        if type(stamp) is not int:
            return None
        observed_at = datetime.fromtimestamp(stamp / 1000, UTC)
        expires_at = observed_at + timedelta(minutes=max_age)
        if not observed_at <= (now or datetime.now(UTC)) < expires_at:
            return None

        frame = radar.sample_image(sources.radar_image(stamp), config["latitude"], config["longitude"], radius)
        nearest = frame["nearest_rain_km"]
    except radar.FEED_ERRORS + (ImportError, OverflowError):
        return None

    checked_at = now or datetime.now(UTC)
    if not observed_at <= checked_at < expires_at or not planning.valid(nearest) or not 0 <= nearest <= radius:
        return None
    return RainDetection(observed_at, expires_at, nearest, radius)

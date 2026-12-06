"""Configuration constants, CSV data paths, booking windows, and scoring defaults."""

from __future__ import annotations

import math
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from models import PreferenceMode, TransportMode

load_dotenv()

PROJECT_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
DATA_DIR = PROJECT_ROOT / "data"
CITIES_CSV_PATH = Path(os.getenv("CITIES_CSV_PATH", str(DATA_DIR / "india_cities.csv")))
HUBS_CSV_PATH = Path(os.getenv("HUBS_CSV_PATH", str(DATA_DIR / "india_hubs.csv")))

DEFAULT_ORIGIN_CITY = os.getenv("DEFAULT_ORIGIN_CITY", "Ropar")
DEFAULT_DESTINATION_CITY = os.getenv("DEFAULT_DESTINATION_CITY", "Lucknow")

DEFAULT_ORIGIN_RADIUS_KM = float(
    os.getenv("ORIGIN_RADIUS_KM", os.getenv("MAX_RADIUS_KM", "80.0"))
)
DEFAULT_DEST_RADIUS_KM = float(
    os.getenv("DEST_RADIUS_KM", os.getenv("MAX_RADIUS_KM", "80.0"))
)

# Hub pruning & corridor anti-backtracking safeguards
MAX_HUBS_PER_MODE = int(os.getenv("MAX_HUBS_PER_MODE", "8"))
MAX_CORRIDOR_DETOUR_RATIO = 1.45

# Standard advance booking windows (Indian Railways ARP = 60 days, Flights = 180 days)
TRAIN_BOOKING_WINDOW_DAYS = 60
FLIGHT_BOOKING_WINDOW_DAYS = 180

# Standard local transfer assumption: bus + auto at Rs 4/km (both first-mile and last-mile)
LOCAL_TRANSFER_RATE_PER_KM = float(os.getenv("FIRST_MILE_RATE_PER_KM", "4.0"))
FIRST_MILE_RATE_PER_KM = LOCAL_TRANSFER_RATE_PER_KM
LOCAL_TRANSFER_DETOUR_FACTOR = 1.25
LOCAL_TRANSFER_AVG_SPEED_KMH = 32.0

# Boarding / security check-in buffers per mode
HUB_BUFFER_MINUTES: dict[TransportMode, int] = {
    "rail": 20,
    "flight": 90,
}

# Scoring weights (lower composite score = better route)
PREFERENCE_WEIGHTS: dict[PreferenceMode, dict[str, float]] = {
    "balanced": {"cost": 0.40, "time": 0.35, "waitlist": 0.25},
    "cheapest": {"cost": 0.70, "time": 0.15, "waitlist": 0.15},
    "fastest": {"cost": 0.15, "time": 0.65, "waitlist": 0.20},
    "reliable": {"cost": 0.25, "time": 0.20, "waitlist": 0.55},
}


def haversine_km(
    origin: tuple[float, float],
    destination: tuple[float, float],
) -> float:
    """Compute great-circle distance in kilometers between two (lat, lon) points."""
    earth_radius_km = 6371.0
    lat1, lon1 = map(math.radians, origin)
    lat2, lon2 = map(math.radians, destination)

    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    )
    return 2 * earth_radius_km * math.asin(math.sqrt(a))


def use_mock_providers() -> bool:
    """Return True when mock providers should be used instead of live APIs."""
    return os.getenv("USE_MOCK_PROVIDERS", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }

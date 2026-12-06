"""Flight transit provider interfaces, pan-India date-aware mock data, and Amadeus stub."""

from __future__ import annotations

import hashlib
import os
from datetime import date
from typing import Protocol

from config import FLIGHT_BOOKING_WINDOW_DAYS, haversine_km
from models import AvailabilityStatus, Hub, TransitLeg


class FlightProvider(Protocol):
    """Interface for querying flight offers from an origin airport to a destination airport."""

    def search_flights(
        self,
        origin_hub: Hub,
        dest_hub: Hub,
        travel_date: date,
    ) -> list[TransitLeg]:
        """Return candidate flight legs from origin_hub to dest_hub."""
        ...


def _fare_multiplier(days_ahead: int) -> float:
    """Reflect realistic advance-booking fare discounts vs. last-minute pricing."""
    if days_ahead <= 3:
        return 1.0
    if days_ahead <= 14:
        return 0.90
    if days_ahead <= 60:
        return 0.80
    return 0.72


def _format_hhmm(minutes_from_midnight: int) -> str:
    """Format total minutes into HH:MM wrap-around clock notation."""
    mins = minutes_from_midnight % (24 * 60)
    return f"{mins // 60:02d}:{mins % 60:02d}"


def _pair_seed(origin_code: str, dest_code: str) -> int:
    """Deterministic seed for repeatable mock flight schedules."""
    digest = hashlib.sha256(f"{origin_code}->{dest_code}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16)


class MockFlightProvider:
    """Provides realistic, date-aware mock flights up to 180 days ahead across India."""

    def search_flights(
        self,
        origin_hub: Hub,
        dest_hub: Hub,
        travel_date: date,
        reference_date: date | None = None,
    ) -> list[TransitLeg]:
        """Return mock flight options within the 180-day booking window."""
        if origin_hub.mode != "flight" or dest_hub.mode != "flight":
            return []
        if origin_hub.code == dest_hub.code:
            return []
        # Sahnewal (LUH) lacks broad trunk connectivity for long-haul routes
        if "LUH" in {origin_hub.code, dest_hub.code}:
            return []

        today = reference_date or date.today()
        days_ahead = (travel_date - today).days
        if days_ahead < 0 or days_ahead > FLIGHT_BOOKING_WINDOW_DAYS:
            return []

        mult = _fare_multiplier(days_ahead)
        if origin_hub.code == "IXC" and dest_hub.code == "LKO":
            return [
                TransitLeg(
                    mode="flight",
                    operator="IndiGo",
                    service_id="6E-6421",
                    service_name="IndiGo Non-Stop",
                    origin_hub_code="IXC",
                    destination_code="LKO",
                    departure_time="09:15",
                    arrival_time="10:40",
                    duration_minutes=85,
                    cost_inr=round(4450.0 * mult, 0),
                    availability=AvailabilityStatus.available(min(18, 7 + days_ahead // 12)),
                    cabin_or_class="Economy",
                ),
                TransitLeg(
                    mode="flight",
                    operator="IndiGo",
                    service_id="6E-218",
                    service_name="IndiGo Non-Stop",
                    origin_hub_code="IXC",
                    destination_code="LKO",
                    departure_time="18:40",
                    arrival_time="20:10",
                    duration_minutes=90,
                    cost_inr=round(5190.0 * mult, 0),
                    availability=AvailabilityStatus.available(min(22, 11 + days_ahead // 12)),
                    cabin_or_class="Economy",
                ),
                TransitLeg(
                    mode="flight",
                    operator="Air India",
                    service_id="AI-462/811",
                    service_name="Air India 1-Stop (via DEL)",
                    origin_hub_code="IXC",
                    destination_code="LKO",
                    departure_time="11:30",
                    arrival_time="15:50",
                    duration_minutes=260,
                    cost_inr=round(6250.0 * mult, 0),
                    availability=AvailabilityStatus.available(min(14, 5 + days_ahead // 15)),
                    cabin_or_class="Economy",
                ),
            ]

        straight_km = haversine_km(
            (origin_hub.latitude, origin_hub.longitude),
            (dest_hub.latitude, dest_hub.longitude),
        )
        if straight_km < 180.0:
            return []

        seed = _pair_seed(origin_hub.code, dest_hub.code)
        dep_min = (7 + (seed % 11)) * 60 + ((seed >> 4) % 4) * 15
        flight_min = max(55, round(38 + (straight_km / 12.2)))
        base_fare = 2400.0 + straight_km * 3.8
        flight_num = 200 + (seed % 700)

        legs = [
            TransitLeg(
                mode="flight",
                operator="IndiGo",
                service_id=f"6E-{flight_num}",
                service_name="IndiGo Non-Stop",
                origin_hub_code=origin_hub.code,
                destination_code=dest_hub.code,
                departure_time=_format_hhmm(dep_min),
                arrival_time=_format_hhmm(dep_min + flight_min),
                duration_minutes=flight_min,
                cost_inr=round(base_fare * mult, 0),
                availability=AvailabilityStatus.available(min(24, 6 + (seed % 7) + days_ahead // 12)),
                cabin_or_class="Economy",
            )
        ]

        if straight_km >= 350.0:
            one_stop_min = flight_min + 145
            legs.append(
                TransitLeg(
                    mode="flight",
                    operator="Air India",
                    service_id=f"AI-{400 + (seed % 500)}",
                    service_name="Air India 1-Stop",
                    origin_hub_code=origin_hub.code,
                    destination_code=dest_hub.code,
                    departure_time=_format_hhmm(dep_min + 180),
                    arrival_time=_format_hhmm(dep_min + 180 + one_stop_min),
                    duration_minutes=one_stop_min,
                    cost_inr=round((base_fare * 1.25) * mult, 0),
                    availability=AvailabilityStatus.available(min(16, 4 + (seed % 5) + days_ahead // 15)),
                    cabin_or_class="Economy",
                )
            )
        return legs


class AmadeusFlightProvider:
    """Skeleton adapter for live Amadeus Flight Offers Search API."""

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        environment: str | None = None,
    ) -> None:
        self.client_id = client_id or os.getenv("AMADEUS_CLIENT_ID", "")
        self.client_secret = client_secret or os.getenv("AMADEUS_CLIENT_SECRET", "")
        self.environment = environment or os.getenv("AMADEUS_ENV", "test")

    def search_flights(
        self,
        origin_hub: Hub,
        dest_hub: Hub,
        travel_date: date,
    ) -> list[TransitLeg]:
        """Query Amadeus Flight Offers Search API for origin_hub -> dest_hub."""
        if not self.api_ready():
            raise RuntimeError(
                "AMADEUS_CLIENT_ID / AMADEUS_CLIENT_SECRET are not configured. "
                "Set USE_MOCK_PROVIDERS=true or add credentials in .env."
            )
        raise NotImplementedError(
            f"Live Amadeus ({self.environment}) integration is not implemented yet "
            f"for {origin_hub.code}->{dest_hub.code}. "
            "Use MockFlightProvider with USE_MOCK_PROVIDERS=true for scoring tests."
        )

    def api_ready(self) -> bool:
        """Return True if Amadeus credentials are set."""
        return bool(self.client_id and self.client_secret)

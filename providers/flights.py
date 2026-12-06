"""Flight transit provider interfaces, pan-India date-aware mock data, and Amadeus stub."""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from datetime import date
from typing import Any, Protocol

import httpx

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


_ISO_DURATION_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?$", re.IGNORECASE)


def _parse_iso_duration_minutes(raw_duration: str) -> int:
    """Parse ISO-8601 durations like 'PT1H25M' or 'PT55M' into integer minutes."""
    match = _ISO_DURATION_RE.match((raw_duration or "").strip())
    if not match:
        return 90
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    return max(1, hours * 60 + minutes)


class AmadeusFlightProvider:
    """Live flight provider powered by Amadeus Flight Offers Search v2 API."""

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        environment: str | None = None,
        max_offers: int = 5,
        timeout_seconds: float = 15.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.client_id = (
            client_id if client_id is not None else os.getenv("AMADEUS_CLIENT_ID", "")
        ).strip()
        self.client_secret = (
            client_secret if client_secret is not None else os.getenv("AMADEUS_CLIENT_SECRET", "")
        ).strip()
        self.environment = (
            environment if environment is not None else os.getenv("AMADEUS_ENV", "test")
        ).strip().lower()
        self.base_url = (
            "https://api.amadeus.com"
            if self.environment in {"prod", "production"}
            else "https://test.api.amadeus.com"
        )
        self.max_offers = max_offers
        self.timeout_seconds = timeout_seconds
        self._client = client
        self._lock = threading.Lock()
        self._access_token: str | None = None
        self._token_expires_at: float = 0.0
        self._offer_cache: dict[tuple[str, str, str], list[TransitLeg]] = {}

    def api_ready(self) -> bool:
        """Return True if Amadeus credentials are set."""
        return bool(self.client_id and self.client_secret)

    def _get_token(self, client: httpx.Client) -> str:
        """Obtain and cache an OAuth2 Bearer token from Amadeus."""
        with self._lock:
            if self._access_token and time.monotonic() < self._token_expires_at:
                return self._access_token

        resp = client.post(
            f"{self.base_url}/v1/security/oauth2/token",
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=self.timeout_seconds,
        )
        if resp.status_code in {401, 403}:
            raise RuntimeError(
                "Amadeus authentication failed. Verify AMADEUS_CLIENT_ID and AMADEUS_CLIENT_SECRET."
            )
        resp.raise_for_status()
        data = resp.json()
        token = str(data["access_token"])
        expires_in = int(data.get("expires_in", 1799))

        with self._lock:
            self._access_token = token
            self._token_expires_at = time.monotonic() + max(60, expires_in - 30)
        return token

    def search_flights(
        self,
        origin_hub: Hub,
        dest_hub: Hub,
        travel_date: date,
    ) -> list[TransitLeg]:
        """Query Amadeus Flight Offers Search v2 API for origin_hub -> dest_hub."""
        if origin_hub.mode != "flight" or dest_hub.mode != "flight" or origin_hub.code == dest_hub.code:
            return []

        days_ahead = (travel_date - date.today()).days
        if days_ahead < 0 or days_ahead > FLIGHT_BOOKING_WINDOW_DAYS:
            return []

        if not self.api_ready():
            raise RuntimeError(
                "AMADEUS_CLIENT_ID / AMADEUS_CLIENT_SECRET are not configured. "
                "Add them to .env (or set USE_MOCK_PROVIDERS=true for offline testing)."
            )

        cache_key = (origin_hub.code, dest_hub.code, travel_date.isoformat())
        with self._lock:
            if cache_key in self._offer_cache:
                return [leg.model_copy() for leg in self._offer_cache[cache_key]]

        if self._client is not None:
            payload = self._fetch_offers_payload(self._client, origin_hub.code, dest_hub.code, travel_date)
        else:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                payload = self._fetch_offers_payload(client, origin_hub.code, dest_hub.code, travel_date)

        carriers: dict[str, str] = {}
        dictionaries = payload.get("dictionaries")
        if isinstance(dictionaries, dict) and isinstance(dictionaries.get("carriers"), dict):
            carriers = {str(k): str(v) for k, v in dictionaries["carriers"].items()}

        legs: list[TransitLeg] = []
        for offer in payload.get("data") or []:
            if not isinstance(offer, dict):
                continue
            itineraries = offer.get("itineraries") or []
            if not itineraries:
                continue
            itin = itineraries[0]
            segments = itin.get("segments") or []
            if not segments:
                continue

            first_seg = segments[0]
            last_seg = segments[-1]
            carrier_code = str(first_seg.get("carrierCode") or "")
            flight_nums = "/".join(
                f"{s.get('carrierCode', '')}-{s.get('number', '')}" for s in segments
            )
            operator_name = carriers.get(carrier_code, carrier_code or "Airline")
            stops_label = "Non-Stop" if len(segments) == 1 else f"{len(segments) - 1}-Stop"

            dep_at = str((first_seg.get("departure") or {}).get("at") or "")
            arr_at = str((last_seg.get("arrival") or {}).get("at") or "")
            dep_hhmm = dep_at[11:16] if len(dep_at) >= 16 else "00:00"
            arr_hhmm = arr_at[11:16] if len(arr_at) >= 16 else "00:00"

            duration_min = _parse_iso_duration_minutes(str(itin.get("duration") or ""))
            grand_total = float((offer.get("price") or {}).get("grandTotal") or 0.0)
            if grand_total <= 0:
                continue

            seats_val = offer.get("numberOfBookableSeats")
            seats = int(seats_val) if isinstance(seats_val, (int, float)) and seats_val > 0 else 1

            cabin = "Economy"
            traveler_pricings = offer.get("travelerPricings") or []
            if traveler_pricings and isinstance(traveler_pricings[0], dict):
                fare_details = traveler_pricings[0].get("fareDetailsBySegment") or []
                if fare_details and isinstance(fare_details[0], dict):
                    raw_cabin = str(fare_details[0].get("cabin") or "ECONOMY")
                    cabin = raw_cabin.title()

            legs.append(
                TransitLeg(
                    mode="flight",
                    operator=operator_name,
                    service_id=flight_nums,
                    service_name=f"{operator_name} {stops_label}",
                    origin_hub_code=origin_hub.code,
                    destination_code=dest_hub.code,
                    departure_time=dep_hhmm,
                    arrival_time=arr_hhmm,
                    duration_minutes=duration_min,
                    cost_inr=round(grand_total, 2),
                    availability=AvailabilityStatus.available(seats),
                    cabin_or_class=cabin,
                )
            )

        with self._lock:
            self._offer_cache[cache_key] = legs
        return [leg.model_copy() for leg in legs]

    def _fetch_offers_payload(
        self,
        client: httpx.Client,
        origin_code: str,
        dest_code: str,
        travel_date: date,
    ) -> dict[str, Any]:
        token = self._get_token(client)
        resp = client.get(
            f"{self.base_url}/v2/shopping/flight-offers",
            headers={"Authorization": f"Bearer {token}"},
            params={
                "originLocationCode": origin_code,
                "destinationLocationCode": dest_code,
                "departureDate": travel_date.isoformat(),
                "adults": 1,
                "currencyCode": "INR",
                "max": self.max_offers,
            },
            timeout=self.timeout_seconds,
        )
        if resp.status_code == 429:
            raise RuntimeError("Amadeus rate limit exceeded (HTTP 429).")
        resp.raise_for_status()
        payload = resp.json()
        return payload if isinstance(payload, dict) else {"data": []}

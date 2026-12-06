"""Local transfer provider (first-mile and last-mile) at a standard Rs 4/km rate."""

from __future__ import annotations

from typing import Literal, Protocol

from config import (
    LOCAL_TRANSFER_AVG_SPEED_KMH,
    LOCAL_TRANSFER_DETOUR_FACTOR,
    LOCAL_TRANSFER_RATE_PER_KM,
    haversine_km,
)
from models import Hub, LocalTransferLeg


class TaxiProvider(Protocol):
    """Interface for first-mile and last-mile local transfer estimators."""

    def get_transfer(
        self,
        point_coords: tuple[float, float],
        hub: Hub,
        direction: Literal["first_mile", "last_mile"] = "first_mile",
    ) -> LocalTransferLeg:
        """Return estimated cost and duration between a city point and a hub."""
        ...


class StandardFirstMileProvider:
    """Estimates first-mile or last-mile transfer at a flat Rs 4/km bus + auto rate."""

    def __init__(
        self,
        rate_per_km: float = LOCAL_TRANSFER_RATE_PER_KM,
        detour_factor: float = LOCAL_TRANSFER_DETOUR_FACTOR,
        avg_speed_kmh: float = LOCAL_TRANSFER_AVG_SPEED_KMH,
    ) -> None:
        self.rate_per_km = rate_per_km
        self.detour_factor = detour_factor
        self.avg_speed_kmh = avg_speed_kmh

    def get_transfer(
        self,
        point_coords: tuple[float, float],
        hub: Hub,
        direction: Literal["first_mile", "last_mile"] = "first_mile",
    ) -> LocalTransferLeg:
        """Compute road-adjusted distance, Rs 4/km fare, and estimated travel time."""
        if direction == "first_mile" and hub.distance_from_origin_km is not None:
            straight_km = hub.distance_from_origin_km
        elif direction == "last_mile" and hub.distance_from_destination_km is not None:
            straight_km = hub.distance_from_destination_km
        else:
            straight_km = haversine_km(point_coords, (hub.latitude, hub.longitude))

        road_km = round(straight_km * self.detour_factor, 1)
        cost_inr = round(road_km * self.rate_per_km, 2)
        duration_minutes = max(5, round((road_km / self.avg_speed_kmh) * 60)) if road_km > 0.2 else 0

        return LocalTransferLeg(
            hub_code=hub.code,
            direction=direction,
            label=f"Bus + Auto (std. ₹{self.rate_per_km:g}/km)",
            road_distance_km=road_km,
            duration_minutes=duration_minutes,
            cost_inr=cost_inr,
            rate_per_km=self.rate_per_km,
        )

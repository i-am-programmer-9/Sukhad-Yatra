"""Pan-India multi-modal route filtering, 3-leg assembly, WL penalization, and ranking."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Literal

from config import (
    DEFAULT_DEST_RADIUS_KM,
    DEFAULT_DESTINATION_CITY,
    DEFAULT_ORIGIN_CITY,
    DEFAULT_ORIGIN_RADIUS_KM,
    FLIGHT_BOOKING_WINDOW_DAYS,
    HUB_BUFFER_MINUTES,
    MAX_CORRIDOR_DETOUR_RATIO,
    MAX_HUBS_PER_MODE,
    PREFERENCE_WEIGHTS,
    TRAIN_BOOKING_WINDOW_DAYS,
    haversine_km,
)
from models import (
    AvailabilityStatus,
    Hub,
    LocalTransferLeg,
    OptimizationResult,
    PreferenceMode,
    RouteOption,
    TransitLeg,
    TransportMode,
)
from providers import (
    FlightProvider,
    HubProvider,
    TaxiProvider,
    TrainProvider,
    get_flight_provider,
    get_hub_provider,
    get_taxi_provider,
    get_train_provider,
)

WL_QUOTA_MULTIPLIERS: dict[str, float] = {
    "GNWL": 1.00,
    "WL": 1.00,
    "RLWL": 1.35,
    "PQWL": 1.60,
    "TQWL": 1.85,
}

_TIER_PRIORITY: dict[str, int] = {
    "major": 0,
    "airport": 0,
    "junction": 1,
    "regional": 2,
}


def filter_hubs_within_radius(
    point_coords: tuple[float, float],
    hubs: list[Hub],
    max_radius_km: float,
    side: Literal["origin", "destination"] = "origin",
) -> tuple[list[Hub], list[Hub]]:
    """Split hubs into (included, excluded) based on straight-line distance from a city."""
    included: list[Hub] = []
    excluded: list[Hub] = []
    dist_field = (
        "distance_from_origin_km" if side == "origin" else "distance_from_destination_km"
    )

    for hub in hubs:
        distance = round(haversine_km(point_coords, (hub.latitude, hub.longitude)), 1)
        annotated = hub.model_copy(update={dist_field: distance})
        if distance <= max_radius_km:
            included.append(annotated)
        else:
            excluded.append(annotated)

    included.sort(key=lambda h: getattr(h, dist_field) or 0.0)
    excluded.sort(key=lambda h: getattr(h, dist_field) or 0.0)
    return included, excluded


def _cap_hubs_per_mode(
    hubs: list[Hub],
    side: Literal["origin", "destination"],
    limit: int,
) -> list[Hub]:
    """Keep up to `limit` hubs per mode, prioritizing proximity and major junctions."""
    dist_field = (
        "distance_from_origin_km" if side == "origin" else "distance_from_destination_km"
    )
    selected: list[Hub] = []
    for mode in ("rail", "flight"):
        mode_hubs = [h for h in hubs if h.mode == mode]
        if len(mode_hubs) <= limit:
            selected.extend(mode_hubs)
            continue
        # Keep closest hubs; break near-ties toward major junctions
        mode_hubs.sort(
            key=lambda h: (
                (getattr(h, dist_field) or 0.0) + _TIER_PRIORITY.get(h.tier, 2) * 8.0,
                getattr(h, dist_field) or 0.0,
            )
        )
        capped = mode_hubs[:limit]
        capped.sort(key=lambda h: getattr(h, dist_field) or 0.0)
        selected.extend(capped)
    return selected


def select_candidate_hub_pairs(
    origin_coords: tuple[float, float],
    dest_coords: tuple[float, float],
    origin_hubs: list[Hub],
    dest_hubs: list[Hub],
    mode_filter: TransportMode | None = None,
    trains_within_window: bool = True,
    max_hubs_per_mode: int = MAX_HUBS_PER_MODE,
) -> list[tuple[Hub, Hub]]:
    """Build valid (origin_hub, dest_hub) pairs with mode matching and detour pruning."""
    capped_origins = _cap_hubs_per_mode(origin_hubs, "origin", max_hubs_per_mode)
    capped_dests = _cap_hubs_per_mode(dest_hubs, "destination", max_hubs_per_mode)
    direct_km = haversine_km(origin_coords, dest_coords)

    pairs: list[tuple[Hub, Hub]] = []
    for o_hub in capped_origins:
        if mode_filter is not None and o_hub.mode != mode_filter:
            continue
        if o_hub.mode == "rail" and not trains_within_window:
            continue

        o_dist = o_hub.distance_from_origin_km or 0.0
        for d_hub in capped_dests:
            if d_hub.mode != o_hub.mode or d_hub.code == o_hub.code:
                continue

            inter_hub_km = haversine_km(
                (o_hub.latitude, o_hub.longitude),
                (d_hub.latitude, d_hub.longitude),
            )
            min_leg_km = 25.0 if o_hub.mode == "rail" else 180.0
            if inter_hub_km < min_leg_km:
                continue

            d_dist = d_hub.distance_from_destination_km or 0.0
            if direct_km > 120.0:
                total_path_km = o_dist + inter_hub_km + d_dist
                if total_path_km > (direct_km * MAX_CORRIDOR_DETOUR_RATIO + 60.0):
                    continue

            pairs.append((o_hub, d_hub))

    return pairs


def calculate_waitlist_penalty(availability: AvailabilityStatus) -> float:
    """Compute a progressive, quota-aware penalty for RAC, WL, and REGRET statuses."""
    status = availability.status_type
    if status in {"AVL", "CNF"}:
        return 0.0
    if status == "RAC":
        return round(min(0.35, 0.10 + 0.01 * availability.waitlist_number), 4)
    if status == "REGRET":
        return 4.0

    wl = availability.waitlist_number
    base_penalty = 0.25 + 0.018 * wl + 0.00018 * (wl**2)
    multiplier = WL_QUOTA_MULTIPLIERS.get(status, 1.0)
    return round(min(3.25, base_penalty * multiplier), 4)


def _normalize(value: float, minimum: float, maximum: float) -> float:
    """Min-max normalize into [0.0, 1.0], returning 0.0 when all values match."""
    if maximum <= minimum:
        return 0.0
    return (value - minimum) / (maximum - minimum)


def score_routes(
    candidates: list[RouteOption],
    preference: PreferenceMode = "balanced",
) -> list[RouteOption]:
    """Normalize cost/time across candidates, apply preference weights, and rank routes."""
    if not candidates:
        return []

    weights = PREFERENCE_WEIGHTS[preference]
    min_cost = min(route.total_cost_inr for route in candidates)
    max_cost = max(route.total_cost_inr for route in candidates)
    min_time = min(route.total_duration_minutes for route in candidates)
    max_time = max(route.total_duration_minutes for route in candidates)

    scored: list[RouteOption] = []
    for route in candidates:
        norm_cost = _normalize(route.total_cost_inr, min_cost, max_cost)
        norm_time = _normalize(float(route.total_duration_minutes), float(min_time), float(max_time))
        composite = (
            weights["cost"] * norm_cost
            + weights["time"] * norm_time
            + weights["waitlist"] * route.waitlist_penalty
        )
        scored.append(route.model_copy(update={"score": round(composite, 4)}))

    scored.sort(
        key=lambda r: (
            r.score,
            r.total_cost_inr,
            r.total_duration_minutes,
        )
    )
    return [
        route.model_copy(update={"rank": idx})
        for idx, route in enumerate(scored, start=1)
    ]


def _fetch_transit_legs(
    origin_hub: Hub,
    dest_hub: Hub,
    travel_date: date,
    train_provider: TrainProvider,
    flight_provider: FlightProvider,
) -> list[TransitLeg]:
    """Dispatch transit search to the matching rail or flight provider for a hub pair."""
    if origin_hub.mode == "rail":
        return train_provider.search_trains(origin_hub, dest_hub, travel_date)
    return flight_provider.search_flights(origin_hub, dest_hub, travel_date)


def optimize_routes(
    origin_city: str = DEFAULT_ORIGIN_CITY,
    destination_city: str = DEFAULT_DESTINATION_CITY,
    travel_date: date | None = None,
    origin_radius_km: float = DEFAULT_ORIGIN_RADIUS_KM,
    dest_radius_km: float = DEFAULT_DEST_RADIUS_KM,
    preference: PreferenceMode = "balanced",
    mode_filter: TransportMode | None = None,
    max_budget_inr: float | None = None,
    max_hubs_per_mode: int = MAX_HUBS_PER_MODE,
    hub_provider: HubProvider | None = None,
    taxi_provider: TaxiProvider | None = None,
    train_provider: TrainProvider | None = None,
    flight_provider: FlightProvider | None = None,
    reference_date: date | None = None,
) -> OptimizationResult:
    """Filter origin & destination hubs by radius, assemble 3-leg routes, and rank."""
    ref_date = reference_date or date.today()
    query_date = travel_date or (ref_date + timedelta(days=1))
    days_ahead = (query_date - ref_date).days

    if days_ahead < 0:
        raise ValueError(
            f"Travel date {query_date.isoformat()} is in the past (today is {ref_date.isoformat()})."
        )
    if days_ahead > FLIGHT_BOOKING_WINDOW_DAYS:
        raise ValueError(
            f"Travel date {query_date.isoformat()} is {days_ahead} days ahead, "
            f"exceeding the {FLIGHT_BOOKING_WINDOW_DAYS}-day maximum advance window."
        )

    hubs_dir = hub_provider or get_hub_provider()
    origin_loc = hubs_dir.resolve_city(origin_city)
    dest_loc = hubs_dir.resolve_city(destination_city)
    all_hubs = hubs_dir.load_hubs()

    origin_coords = (origin_loc.latitude, origin_loc.longitude)
    dest_coords = (dest_loc.latitude, dest_loc.longitude)

    warnings: list[str] = []
    trains_within_window = days_ahead <= TRAIN_BOOKING_WINDOW_DAYS
    if not trains_within_window:
        warnings.append(
            f"Date is {days_ahead} days ahead (Indian Railways ARP is {TRAIN_BOOKING_WINDOW_DAYS} days). "
            f"Train bookings are not yet open; showing flights only (up to {FLIGHT_BOOKING_WINDOW_DAYS} days)."
        )

    included_origins, excluded_origins = filter_hubs_within_radius(
        point_coords=origin_coords,
        hubs=all_hubs,
        max_radius_km=origin_radius_km,
        side="origin",
    )
    included_dests, excluded_dests = filter_hubs_within_radius(
        point_coords=dest_coords,
        hubs=all_hubs,
        max_radius_km=dest_radius_km,
        side="destination",
    )

    first_mile_tool = taxi_provider or get_taxi_provider()
    trains = train_provider or get_train_provider()
    flights = flight_provider or get_flight_provider()

    first_mile_cache: dict[str, LocalTransferLeg] = {}
    last_mile_cache: dict[str, LocalTransferLeg] = {}

    hub_pairs = select_candidate_hub_pairs(
        origin_coords=origin_coords,
        dest_coords=dest_coords,
        origin_hubs=included_origins,
        dest_hubs=included_dests,
        mode_filter=mode_filter,
        trains_within_window=trains_within_window,
        max_hubs_per_mode=max_hubs_per_mode,
    )

    candidates: list[RouteOption] = []
    for o_hub, d_hub in hub_pairs:
        if o_hub.code not in first_mile_cache:
            first_mile_cache[o_hub.code] = first_mile_tool.get_transfer(
                origin_coords, o_hub, direction="first_mile"
            )
        if d_hub.code not in last_mile_cache:
            last_mile_cache[d_hub.code] = first_mile_tool.get_transfer(
                dest_coords, d_hub, direction="last_mile"
            )

        first_mile_leg = first_mile_cache[o_hub.code]
        last_mile_leg = last_mile_cache[d_hub.code]
        transit_legs = _fetch_transit_legs(o_hub, d_hub, query_date, trains, flights)
        buffer_minutes = HUB_BUFFER_MINUTES[o_hub.mode]

        for leg in transit_legs:
            total_cost = round(
                first_mile_leg.cost_inr + leg.cost_inr + last_mile_leg.cost_inr, 2
            )
            if max_budget_inr is not None and total_cost > max_budget_inr:
                continue

            total_duration = (
                first_mile_leg.duration_minutes
                + buffer_minutes
                + leg.duration_minutes
                + last_mile_leg.duration_minutes
            )
            penalty = calculate_waitlist_penalty(leg.availability)
            candidates.append(
                RouteOption(
                    origin_hub=o_hub,
                    dest_hub=d_hub,
                    first_mile_leg=first_mile_leg,
                    transit_leg=leg,
                    last_mile_leg=last_mile_leg,
                    buffer_minutes=buffer_minutes,
                    total_cost_inr=total_cost,
                    total_duration_minutes=total_duration,
                    waitlist_penalty=penalty,
                    score=0.0,
                    rank=0,
                )
            )

    ranked_routes = score_routes(candidates, preference=preference)
    return OptimizationResult(
        origin_city=origin_loc,
        destination_city=dest_loc,
        routes=ranked_routes,
        included_origin_hubs=included_origins,
        excluded_origin_hubs=excluded_origins,
        included_dest_hubs=included_dests,
        excluded_dest_hubs=excluded_dests,
        days_ahead=days_ahead,
        warnings=warnings,
    )

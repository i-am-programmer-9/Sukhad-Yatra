"""Pan-India multi-modal route filtering, 3-leg assembly, WL penalization, and ranking."""

from __future__ import annotations

import inspect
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
    MAX_FLIGHT_PAIRS,
    MAX_HUBS_PER_MODE,
    MAX_RAIL_PAIRS,
    MAX_TRAINS_TOTAL,
    MIN_RAIL_RESULTS,
    PREFERENCE_CLASS_ORDER,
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
from providers.railway_db import get_catalog_pair_counts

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
        # Keep closest hubs; within city limits (<=8km) prefer major terminals over junctions/regional
        mode_hubs.sort(
            key=lambda h: (
                (getattr(h, dist_field) or 0.0)
                + (
                    _TIER_PRIORITY.get(h.tier, 2) * 8.0
                    if (getattr(h, dist_field) or 0.0) <= 8.0
                    else (35.0 if h.tier == "regional" else _TIER_PRIORITY.get(h.tier, 2) * 10.0)
                ),
                getattr(h, dist_field) or 0.0,
            )
        )
        capped = mode_hubs[:limit]
        capped.sort(key=lambda h: getattr(h, dist_field) or 0.0)
        selected.extend(capped)
    return selected


def _pair_priority_score(
    o_hub: Hub,
    d_hub: Hub,
    direct_km: float,
    inter_hub_km: float,
    preference: PreferenceMode,
    catalog_count: int | None = None,
) -> float:
    """Estimate corridor quality from geometry, hub tier, and optional DB connectivity."""
    o_dist = o_hub.distance_from_origin_km or 0.0
    d_dist = d_hub.distance_from_destination_km or 0.0
    d_penalty = d_dist if d_dist <= 15.0 else d_dist * 1.8
    local_overhead = o_dist + d_penalty
    detour_km = max(0.0, (o_dist + inter_hub_km + d_dist) - direct_km)

    # Doorstep stations (<= 8 km) keep local terminal tie-breaker; >8km penalize junctions/regional heavily
    o_tier = (
        _TIER_PRIORITY.get(o_hub.tier, 2) * 8.0
        if o_dist <= 8.0
        else (35.0 if o_hub.tier == "regional" else _TIER_PRIORITY.get(o_hub.tier, 2) * 10.0)
    )
    d_tier = (
        _TIER_PRIORITY.get(d_hub.tier, 2) * 8.0
        if d_dist <= 8.0
        else (35.0 if d_hub.tier == "regional" else _TIER_PRIORITY.get(d_hub.tier, 2) * 10.0)
    )

    local_weight = 1.45 if preference == "fastest" else 1.0
    score = local_overhead * local_weight + detour_km * 1.2 + o_tier + d_tier
    if catalog_count is not None:
        if catalog_count > 0:
            score -= min(24.0, catalog_count * 2.0)
        else:
            score += 60.0
    return score


def _pick_diverse_top_pairs(
    scored_pairs: list[tuple[float, Hub, Hub]],
    limit: int,
) -> list[tuple[Hub, Hub]]:
    """Select up to `limit` best pairs; cover distinct origins and avoid repeating non-major dests."""
    if limit <= 0 or not scored_pairs:
        return []

    scored_pairs.sort(key=lambda item: item[0])
    chosen: list[tuple[Hub, Hub]] = []
    overflow: list[tuple[Hub, Hub]] = []
    seen_origin_keys: set[str] = set()
    non_major_dest_used: set[str] = set()

    for _, o_hub, d_hub in scored_pairs:
        o_dist = o_hub.distance_from_origin_km if o_hub.distance_from_origin_km is not None else 999.0
        o_key = f"station:{o_hub.code}" if o_dist <= 15.0 else f"city:{o_hub.city.lower()}"
        d_dist = (
            d_hub.distance_from_destination_km
            if d_hub.distance_from_destination_km is not None
            else 999.0
        )
        # Do not let multiple origins target the same distant non-major station in Pass 1
        non_major_repeat = d_hub.tier != "major" and d_dist > 15.0 and d_hub.code in non_major_dest_used
        if o_key not in seen_origin_keys and not non_major_repeat:
            seen_origin_keys.add(o_key)
            if d_hub.tier != "major":
                non_major_dest_used.add(d_hub.code)
            chosen.append((o_hub, d_hub))
            if len(chosen) >= limit:
                return chosen
        else:
            overflow.append((o_hub, d_hub))

    for pair in overflow:
        if len(chosen) >= limit:
            break
        chosen.append(pair)
    return chosen


def select_candidate_hub_pairs(
    origin_coords: tuple[float, float],
    dest_coords: tuple[float, float],
    origin_hubs: list[Hub],
    dest_hubs: list[Hub],
    mode_filter: TransportMode | None = None,
    trains_within_window: bool = True,
    max_hubs_per_mode: int = MAX_HUBS_PER_MODE,
    preference: PreferenceMode = "balanced",
    max_rail_pairs: int = MAX_RAIL_PAIRS,
    max_flight_pairs: int = MAX_FLIGHT_PAIRS,
) -> list[tuple[Hub, Hub]]:
    """Build query-driven, ranked (origin_hub, dest_hub) pairs without cartesian bloat."""
    capped_origins = _cap_hubs_per_mode(origin_hubs, "origin", max_hubs_per_mode)
    capped_dests = _cap_hubs_per_mode(dest_hubs, "destination", max_hubs_per_mode)
    direct_km = haversine_km(origin_coords, dest_coords)

    rail_scored: list[tuple[float, Hub, Hub]] = []
    flight_scored: list[tuple[float, Hub, Hub]] = []

    rail_counts = (
        get_catalog_pair_counts(
            [h.code for h in capped_origins if h.mode == "rail"],
            [h.code for h in capped_dests if h.mode == "rail"],
        )
        if trains_within_window and mode_filter != "flight"
        else {}
    )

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

            cat_count = (
                rail_counts.get((o_hub.code, d_hub.code), 0)
                if (o_hub.mode == "rail" and rail_counts)
                else None
            )
            rank_score = _pair_priority_score(
                o_hub,
                d_hub,
                direct_km,
                inter_hub_km,
                preference,
                catalog_count=cat_count,
            )
            if o_hub.mode == "rail":
                rail_scored.append((rank_score, o_hub, d_hub))
            else:
                flight_scored.append((rank_score, o_hub, d_hub))

    effective_rail_limit = (
        min(max_rail_pairs, 2) if preference == "fastest" and mode_filter is None else max_rail_pairs
    )
    selected_rail = _pick_diverse_top_pairs(rail_scored, effective_rail_limit)
    selected_flight = _pick_diverse_top_pairs(flight_scored, max_flight_pairs)
    return selected_rail + selected_flight


def is_viable_availability(availability: AvailabilityStatus) -> bool:
    """Return True if status is bookable and within standard WL caps.

    Excludes REGRET, GNWL/WL > 40, RLWL >= 20, PQWL >= 15, and TQWL >= 10.
    """
    status = availability.status_type
    if status == "REGRET":
        return False
    wl = availability.waitlist_number
    if status in {"GNWL", "WL"}:
        return wl <= 40
    if status == "RLWL":
        return wl < 20
    if status == "PQWL":
        return wl < 15
    if status == "TQWL":
        return wl < 10
    return True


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
    preferred_classes: tuple[str, ...] | None = None,
    max_transit_fare_inr: float | None = None,
    max_classes_per_train: int | None = None,
    strict_classes: bool = False,
) -> list[TransitLeg]:
    """Dispatch transit search to the matching rail or flight provider for a hub pair."""
    if origin_hub.mode == "rail":
        params = inspect.signature(train_provider.search_trains).parameters
        kwargs: dict[str, object] = {}
        if "preferred_classes" in params:
            kwargs["preferred_classes"] = preferred_classes
        if "max_transit_fare_inr" in params:
            kwargs["max_transit_fare_inr"] = max_transit_fare_inr
        if "max_classes" in params and max_classes_per_train is not None:
            kwargs["max_classes"] = max_classes_per_train
        if "strict_classes" in params:
            kwargs["strict_classes"] = strict_classes
        return train_provider.search_trains(origin_hub, dest_hub, travel_date, **kwargs)  # type: ignore[arg-type]
    return flight_provider.search_flights(origin_hub, dest_hub, travel_date)


def _append_route_option(
    candidates: list[RouteOption],
    o_hub: Hub,
    d_hub: Hub,
    first_mile_leg: LocalTransferLeg,
    last_mile_leg: LocalTransferLeg,
    leg: TransitLeg,
    max_budget_inr: float | None,
    wl_fallback_rail: list[RouteOption] | None = None,
) -> str:
    """Assemble and append a RouteOption if viable and within budget."""
    total_cost = round(
        first_mile_leg.cost_inr + leg.cost_inr + last_mile_leg.cost_inr, 2
    )
    if max_budget_inr is not None and total_cost > max_budget_inr:
        return "over_budget"

    buffer_minutes = HUB_BUFFER_MINUTES[o_hub.mode]
    total_duration = (
        first_mile_leg.duration_minutes
        + buffer_minutes
        + leg.duration_minutes
        + last_mile_leg.duration_minutes
    )
    penalty = calculate_waitlist_penalty(leg.availability)
    option = RouteOption(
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
    if not is_viable_availability(leg.availability):
        if (
            wl_fallback_rail is not None
            and o_hub.mode == "rail"
            and leg.availability.status_type != "REGRET"
        ):
            wl_fallback_rail.append(option)
        return "filtered_unviable"

    candidates.append(option)
    return "added"


def _train_proximity_rank(o_hub: Hub, d_hub: Hub, train: dict[str, object]) -> float:
    """Rank individual trains globally giving higher priority to nearby stations."""
    o_dist = o_hub.distance_from_origin_km or 0.0
    d_dist = d_hub.distance_from_destination_km or 0.0
    d_pen = d_dist if d_dist <= 15.0 else d_dist * 1.8
    tier_pen = (
        0.0
        if o_dist <= 8.0
        else (35.0 if o_hub.tier == "regional" else _TIER_PRIORITY.get(o_hub.tier, 2) * 10.0)
    )
    duration = float(train.get("duration_minutes") or 600)
    return (o_dist + d_pen + tier_pen) * 10.0 + duration * 0.1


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
    max_rail_pairs: int = MAX_RAIL_PAIRS,
    max_flight_pairs: int = MAX_FLIGHT_PAIRS,
    max_trains_total: int = MAX_TRAINS_TOTAL,
    pace_rate_limit: bool = False,
    preferred_classes: tuple[str, ...] | None = None,
    max_classes_per_train: int | None = None,
    strict_classes: bool = False,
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

    effective_mode_filter = mode_filter
    rail_ready = not hasattr(trains, "api_ready") or trains.api_ready()
    flight_ready = not hasattr(flights, "api_ready") or flights.api_ready()

    if effective_mode_filter == "rail" and not rail_ready:
        raise RuntimeError(
            "IRCTC_DEV_API_KEY is not configured. Add IRCTC_DEV_API_KEY to .env for live trains "
            "(or set USE_MOCK_PROVIDERS=true / pass --mock)."
        )
    if effective_mode_filter == "flight" and not flight_ready:
        raise RuntimeError(
            "IGNAV_API_KEY is not configured. "
            "Add it to .env for live flights (or set USE_MOCK_PROVIDERS=true / pass --mock)."
        )
    if effective_mode_filter is None:
        if not rail_ready and not flight_ready:
            raise RuntimeError(
                "Live API credentials are not configured. Set IRCTC_DEV_API_KEY (and optionally "
                "IGNAV_API_KEY) in .env, or pass --mock."
            )
        if not rail_ready:
            effective_mode_filter = "flight"
            warnings.append(
                "Live rail search skipped: IRCTC_DEV_API_KEY is not configured."
            )
        elif not flight_ready:
            effective_mode_filter = "rail"
            warnings.append(
                "Live flight search skipped: IGNAV_API_KEY is not configured."
            )

    first_mile_cache: dict[str, LocalTransferLeg] = {}
    last_mile_cache: dict[str, LocalTransferLeg] = {}

    hub_pairs = select_candidate_hub_pairs(
        origin_coords=origin_coords,
        dest_coords=dest_coords,
        origin_hubs=included_origins,
        dest_hubs=included_dests,
        mode_filter=effective_mode_filter,
        trains_within_window=trains_within_window,
        max_hubs_per_mode=max_hubs_per_mode,
        preference=preference,
        max_rail_pairs=max_rail_pairs,
        max_flight_pairs=max_flight_pairs,
    )

    effective_classes = preferred_classes or PREFERENCE_CLASS_ORDER[preference]
    candidates: list[RouteOption] = []
    wl_fallback_rail: list[RouteOption] = []
    pair_errors: list[str] = []
    deferred_rail_checks = 0
    retry_after_seconds = 0
    filtered_unviable = 0

    def _get_transfers(o_hub: Hub, d_hub: Hub) -> tuple[LocalTransferLeg, LocalTransferLeg]:
        if o_hub.code not in first_mile_cache:
            first_mile_cache[o_hub.code] = first_mile_tool.get_transfer(
                origin_coords, o_hub, direction="first_mile"
            )
        if d_hub.code not in last_mile_cache:
            last_mile_cache[d_hub.code] = first_mile_tool.get_transfer(
                dest_coords, d_hub, direction="last_mile"
            )
        return first_mile_cache[o_hub.code], last_mile_cache[d_hub.code]

    rail_pairs = [(o, d) for o, d in hub_pairs if o.mode == "rail"]
    flight_pairs = [(o, d) for o, d in hub_pairs if o.mode == "flight"]

    # When provider supports local discovery + prioritized batching, rank trains globally
    # by nearby station proximity, cap to max_trains_total (20), and enforce 10 req/min.
    if rail_pairs and hasattr(trains, "discover_trains") and hasattr(trains, "fetch_prioritized_batch"):
        scored_rail_tasks: list[tuple[float, Hub, Hub, dict[str, object], float | None]] = []
        discovery_deferred = 0
        discovery_retry = 0
        for pair_idx, (o_hub, d_hub) in enumerate(rail_pairs):
            fm, lm = _get_transfers(o_hub, d_hub)
            rem_budget: float | None = None
            if max_budget_inr is not None:
                rem_budget = round(max_budget_inr - (fm.cost_inr + lm.cost_inr), 2)
                if rem_budget <= 0:
                    continue
            try:
                discovered = trains.discover_trains(  # type: ignore[attr-defined]
                    o_hub,
                    d_hub,
                    query_date,
                    reference_date=ref_date,
                    pace_rate_limit=pace_rate_limit,
                )
            except RuntimeError as exc:
                msg = str(exc).lower()
                if "authentication failed" in msg or "402" in msg:
                    raise
                if "429" in msg or "rate limit" in msg:
                    discovery_deferred = len(rail_pairs) - pair_idx
                    discovery_retry = max(discovery_retry, 62)
                    break
                pair_errors.append(f"{o_hub.code}->{d_hub.code}: {exc}")
                continue
            for tr in discovered:
                scored_rail_tasks.append(
                    (_train_proximity_rank(o_hub, d_hub, tr), o_hub, d_hub, tr, rem_budget)
                )

        scored_rail_tasks.sort(key=lambda item: item[0])
        if max_trains_total > 0 and len(scored_rail_tasks) > max_trains_total:
            scored_rail_tasks = scored_rail_tasks[:max_trains_total]

        prioritized_tasks = [
            (o_hub, d_hub, tr, rem_budget)
            for _, o_hub, d_hub, tr, rem_budget in scored_rail_tasks
        ]
        batch_params = inspect.signature(trains.fetch_prioritized_batch).parameters  # type: ignore[attr-defined]
        batch_kwargs: dict[str, object] = {
            "preferred_classes": effective_classes,
            "pace_rate_limit": pace_rate_limit,
        }
        if "max_classes" in batch_params and max_classes_per_train is not None:
            batch_kwargs["max_classes"] = max_classes_per_train
        if "strict_classes" in batch_params:
            batch_kwargs["strict_classes"] = strict_classes
        batch_legs, deferred_rail_checks, retry_after_seconds = trains.fetch_prioritized_batch(  # type: ignore[attr-defined]
            prioritized_tasks,
            query_date,
            **batch_kwargs,
        )
        if discovery_deferred > 0:
            deferred_rail_checks += discovery_deferred
            retry_after_seconds = max(retry_after_seconds, discovery_retry)
        for o_hub, d_hub, leg in batch_legs:
            if strict_classes and effective_classes and leg.cabin_or_class not in effective_classes:
                continue
            fm, lm = _get_transfers(o_hub, d_hub)
            if (
                _append_route_option(
                    candidates, o_hub, d_hub, fm, lm, leg, max_budget_inr, wl_fallback_rail
                )
                == "filtered_unviable"
            ):
                filtered_unviable += 1

        if deferred_rail_checks > 0:
            warnings.append(
                f"Checked nearest live availability within the 10 req/min free-tier limit; "
            )
        remaining_pairs = flight_pairs
    else:
        remaining_pairs = hub_pairs

    for o_hub, d_hub in remaining_pairs:
        first_mile_leg, last_mile_leg = _get_transfers(o_hub, d_hub)
        remaining_budget: float | None = None
        if max_budget_inr is not None:
            remaining_budget = round(
                max_budget_inr - (first_mile_leg.cost_inr + last_mile_leg.cost_inr), 2
            )
            if remaining_budget <= 0:
                continue
        if o_hub.mode == "flight" and remaining_budget is not None and remaining_budget < 1500.0:
            warnings.append(
                f"Skipped flight search {o_hub.code}->{d_hub.code} to save credits "
                f"(remaining budget ₹{remaining_budget:,.0f} < ₹1,500)."
            )
            continue

        try:
            transit_legs = _fetch_transit_legs(
                o_hub,
                d_hub,
                query_date,
                trains,
                flights,
                preferred_classes=effective_classes,
                max_transit_fare_inr=remaining_budget,
                max_classes_per_train=max_classes_per_train,
                strict_classes=strict_classes,
            )
        except RuntimeError as exc:
            msg = str(exc).lower()
            if "authentication failed" in msg or "limit" in msg:
                raise
            pair_errors.append(f"{o_hub.code}->{d_hub.code}: {exc}")
            continue

        for leg in transit_legs:
            if (
                strict_classes
                and effective_classes
                and o_hub.mode == "rail"
                and leg.cabin_or_class not in effective_classes
            ):
                continue
            if (
                _append_route_option(
                    candidates,
                    o_hub,
                    d_hub,
                    first_mile_leg,
                    last_mile_leg,
                    leg,
                    max_budget_inr,
                    wl_fallback_rail,
                )
                == "filtered_unviable"
            ):
                filtered_unviable += 1

    rail_count = sum(1 for r in candidates if r.transit_leg.mode == "rail")
    if rail_count < MIN_RAIL_RESULTS and wl_fallback_rail:
        wl_fallback_rail.sort(
            key=lambda r: (r.waitlist_penalty, r.total_duration_minutes, r.total_cost_inr)
        )
        needed = MIN_RAIL_RESULTS - rail_count
        restored = wl_fallback_rail[:needed]
        candidates.extend(restored)
        filtered_unviable = max(0, filtered_unviable - len(restored))
        warnings.append(
            f"Relaxed waitlist limits for {len(restored)} option(s) to ensure at least {MIN_RAIL_RESULTS} rail results."
        )

    if filtered_unviable > 0:
        warnings.append(
            f"Filtered out {filtered_unviable} unviable option(s) (REGRET or GNWL>40 / RLWL>=20 / PQWL>=15 / TQWL>=10)."
        )

    if pair_errors:
        if not candidates:
            raise RuntimeError(pair_errors[0])
        warnings.append(f"Some hub pairs returned errors ({len(pair_errors)} skipped).")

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
        deferred_rail_checks=deferred_rail_checks,
        retry_after_seconds=retry_after_seconds,
        warnings=warnings,
    )

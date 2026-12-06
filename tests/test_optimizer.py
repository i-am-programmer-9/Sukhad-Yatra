"""Unit tests for CSV hub directory, dual-radius 3-leg routing, WL rules, and pan-India queries."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from config import haversine_km
from gui import format_route_breakdown, format_route_row, status_tag_for
from main import parse_travel_date_input
from models import AvailabilityStatus
from optimizer import (
    calculate_waitlist_penalty,
    filter_hubs_within_radius,
    optimize_routes,
    select_candidate_hub_pairs,
)
from providers import (
    AmadeusFlightProvider,
    CSVHubProvider,
    RapidAPITrainProvider,
    StandardFirstMileProvider,
    get_flight_provider,
    get_train_provider,
)


def test_csv_hub_provider_loads_cities_and_resolves_aliases() -> None:
    """CSV hub provider resolves city names and aliases across India."""
    provider = CSVHubProvider()
    cities = provider.load_cities()
    hubs = provider.load_hubs()

    assert len(cities) >= 40
    assert len(hubs) >= 100
    assert provider.resolve_city("Rupnagar").name == "Ropar"
    assert provider.resolve_city("Bangalore").name == "Bengaluru"
    assert provider.resolve_city("Banaras").name == "Varanasi"


def test_dual_radius_80km_around_ropar_and_lucknow() -> None:
    """At 80 km, Lucknow includes LKO/LJN/BBK/ON/CNB/KNU while excluding Ayodhya (AYC/AY/AYJ)."""
    provider = CSVHubProvider()
    ropar = provider.resolve_city("Ropar")
    lucknow = provider.resolve_city("Lucknow")
    hubs = provider.load_hubs()

    orig_in_80, _ = filter_hubs_within_radius(
        (ropar.latitude, ropar.longitude), hubs, 80.0, side="origin"
    )
    assert {h.code for h in orig_in_80 if h.mode == "rail"} == {
        "RPAR",
        "SIR",
        "CDG",
        "KLK",
        "RPJ",
        "LDH",
        "PTA",
        "UMB",
    }
    assert "IXC" in {h.code for h in orig_in_80 if h.mode == "flight"}

    dest_in_80, dest_out_80 = filter_hubs_within_radius(
        (lucknow.latitude, lucknow.longitude), hubs, 80.0, side="destination"
    )
    dest_codes_80 = {h.code for h in dest_in_80}
    assert {"LKO", "LJN", "BBK", "ON", "CNB", "KNU"}.issubset(dest_codes_80)
    assert "AYC" not in dest_codes_80
    assert "AY" not in dest_codes_80

    dest_in_140, _ = filter_hubs_within_radius(
        (lucknow.latitude, lucknow.longitude), hubs, 140.0, side="destination"
    )
    assert {"AYC", "AY", "AYJ"}.issubset({h.code for h in dest_in_140})
    assert dest_out_80[0].distance_from_destination_km > 80.0


def test_three_leg_cost_and_duration_combines_first_and_last_mile() -> None:
    """3-leg route totals include first-mile + main leg + last-mile (at Rs 4/km) + buffer."""
    today = date.today()
    res = optimize_routes(
        origin_city="Ropar",
        destination_city="Lucknow",
        travel_date=today + timedelta(days=10),
        origin_radius_km=80.0,
        dest_radius_km=80.0,
        reference_date=today,
    )
    assert res.routes
    kanpur_routes = [r for r in res.routes if r.dest_hub.code == "CNB"]
    assert kanpur_routes

    sample = kanpur_routes[0]
    assert sample.first_mile_leg.direction == "first_mile"
    assert sample.last_mile_leg.direction == "last_mile"
    assert sample.last_mile_leg.rate_per_km == 4.0
    assert sample.total_cost_inr == pytest.approx(
        sample.first_mile_leg.cost_inr
        + sample.transit_leg.cost_inr
        + sample.last_mile_leg.cost_inr
    )
    assert sample.total_duration_minutes == (
        sample.first_mile_leg.duration_minutes
        + sample.buffer_minutes
        + sample.transit_leg.duration_minutes
        + sample.last_mile_leg.duration_minutes
    )


def test_pan_india_city_pair_works_end_to_end() -> None:
    """Any major Indian city pair (e.g. Delhi->Varanasi, Mumbai->Pune) optimizes cleanly."""
    today = date.today()

    del_vns = optimize_routes(
        origin_city="Delhi",
        destination_city="Varanasi",
        travel_date=today + timedelta(days=30),
        origin_radius_km=80.0,
        dest_radius_km=80.0,
        reference_date=today,
    )
    assert del_vns.routes
    assert any(r.transit_leg.mode == "rail" for r in del_vns.routes)
    assert any(r.transit_leg.mode == "flight" for r in del_vns.routes)

    bom_pnq = optimize_routes(
        origin_city="Mumbai",
        destination_city="Pune",
        travel_date=today + timedelta(days=15),
        origin_radius_km=80.0,
        dest_radius_km=80.0,
        reference_date=today,
    )
    assert bom_pnq.routes
    assert all(r.transit_leg.mode == "rail" for r in bom_pnq.routes)


def test_anti_backtracking_prunes_excessive_detours() -> None:
    """Hub pair selection skips zero-distance and extreme backtracking pairs."""
    provider = CSVHubProvider()
    mumbai = provider.resolve_city("Mumbai")
    pune = provider.resolve_city("Pune")
    hubs = provider.load_hubs()

    orig_hubs, _ = filter_hubs_within_radius(
        (mumbai.latitude, mumbai.longitude), hubs, 80.0, side="origin"
    )
    dest_hubs, _ = filter_hubs_within_radius(
        (pune.latitude, pune.longitude), hubs, 80.0, side="destination"
    )
    pairs = select_candidate_hub_pairs(
        (mumbai.latitude, mumbai.longitude),
        (pune.latitude, pune.longitude),
        orig_hubs,
        dest_hubs,
    )
    assert pairs
    assert all(o.code != d.code for o, d in pairs)
    # Short Mumbai-Pune distance (<180 km) should not pair BOM->PNQ flights
    assert all(o.mode == "rail" for o, _ in pairs)


def test_modern_waitlist_penalty_by_quota_and_regret() -> None:
    """Penalties follow CNF < RAC < GNWL < RLWL < PQWL < TQWL < REGRET."""
    p_cnf = calculate_waitlist_penalty(AvailabilityStatus.confirmed())
    p_rac = calculate_waitlist_penalty(AvailabilityStatus.rac(4))
    p_gnwl = calculate_waitlist_penalty(AvailabilityStatus.waitlist(10, "GNWL"))
    p_rlwl = calculate_waitlist_penalty(AvailabilityStatus.waitlist(10, "RLWL"))
    p_pqwl = calculate_waitlist_penalty(AvailabilityStatus.waitlist(10, "PQWL"))
    p_tqwl = calculate_waitlist_penalty(AvailabilityStatus.waitlist(10, "TQWL"))
    p_regret = calculate_waitlist_penalty(AvailabilityStatus.regret())

    assert p_cnf == 0.0
    assert 0.0 < p_rac < p_gnwl < p_rlwl < p_pqwl < p_tqwl < p_regret


def test_booking_windows_60_days_trains_and_180_days_flights() -> None:
    """Trains open up to 60d ahead; 61-180d shows flights only; >180d or <0d raises."""
    today = date.today()

    res_45 = optimize_routes(travel_date=today + timedelta(days=45), reference_date=today)
    assert res_45.days_ahead == 45
    assert res_45.warnings == []
    assert any(r.transit_leg.mode == "rail" for r in res_45.routes)
    assert any(r.transit_leg.mode == "flight" for r in res_45.routes)

    res_120 = optimize_routes(travel_date=today + timedelta(days=120), reference_date=today)
    assert res_120.days_ahead == 120
    assert res_120.warnings
    assert "60 days" in res_120.warnings[0]
    assert res_120.routes
    assert all(r.transit_leg.mode == "flight" for r in res_120.routes)

    with pytest.raises(ValueError, match="past"):
        optimize_routes(travel_date=today - timedelta(days=1), reference_date=today)

    with pytest.raises(ValueError, match="180-day"):
        optimize_routes(travel_date=today + timedelta(days=181), reference_date=today)


def test_parse_travel_date_input_formats() -> None:
    """CLI date parser accepts ISO dates and +N day offsets within 0..180 days."""
    ref = date(2026, 12, 6)
    assert parse_travel_date_input("2026-12-20", today=ref) == date(2026, 12, 20)
    assert parse_travel_date_input("+60", today=ref) == ref + timedelta(days=60)
    assert parse_travel_date_input("180", today=ref) == ref + timedelta(days=180)

    with pytest.raises(ValueError):
        parse_travel_date_input("+181", today=ref)


def test_live_provider_stubs_require_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live provider stubs surface clear errors when credentials are missing."""
    monkeypatch.delenv("RAPIDAPI_KEY", raising=False)
    monkeypatch.delenv("AMADEUS_CLIENT_ID", raising=False)
    monkeypatch.delenv("AMADEUS_CLIENT_SECRET", raising=False)

    provider = CSVHubProvider()
    hubs = {h.code: h for h in provider.load_hubs()}

    train_provider = get_train_provider(force_mock=False)
    flight_provider = get_flight_provider(force_mock=False)
    assert isinstance(train_provider, RapidAPITrainProvider)
    assert isinstance(flight_provider, AmadeusFlightProvider)

    with pytest.raises(RuntimeError, match="RAPIDAPI_KEY"):
        train_provider.search_trains(hubs["CDG"], hubs["LKO"], date(2026, 12, 10))
    with pytest.raises(RuntimeError, match="AMADEUS_CLIENT_ID"):
        flight_provider.search_flights(hubs["IXC"], hubs["LKO"], date(2026, 12, 10))


def test_first_mile_and_last_mile_rates() -> None:
    """Local transfer provider applies Rs 4/km consistently to both ends."""
    csv_hubs = {h.code: h for h in CSVHubProvider().load_hubs()}
    transfer = StandardFirstMileProvider()
    ropar = CSVHubProvider().resolve_city("Ropar")
    lucknow = CSVHubProvider().resolve_city("Lucknow")

    first = transfer.get_transfer((ropar.latitude, ropar.longitude), csv_hubs["CDG"], "first_mile")
    last = transfer.get_transfer((lucknow.latitude, lucknow.longitude), csv_hubs["CNB"], "last_mile")

    assert first.cost_inr == round(first.road_distance_km * 4.0, 2)
    assert last.cost_inr == round(last.road_distance_km * 4.0, 2)
    assert haversine_km((lucknow.latitude, lucknow.longitude), (csv_hubs["CNB"].latitude, csv_hubs["CNB"].longitude)) < 80.0


def test_avl_seat_count_display_and_kota_support() -> None:
    """Confirmed routes display 'AVL - <seats>' and Kota routes resolve nearby stations."""
    today = date.today()
    res = optimize_routes(
        origin_city="Ropar",
        destination_city="Kota",
        travel_date=today + timedelta(days=10),
        origin_radius_km=80.0,
        dest_radius_km=80.0,
        reference_date=today,
    )
    assert {h.code for h in res.included_dest_hubs} == {"KOTA", "DKNT", "BUDI", "RMA"}
    assert res.excluded_dest_hubs[0].code == "SWM"

    avl_routes = [r for r in res.routes if r.transit_leg.availability.status_type == "AVL"]
    assert avl_routes
    for route in avl_routes:
        avail = route.transit_leg.availability
        assert avail.available_seats > 0
        assert avail.raw_label == f"AVL - {avail.available_seats}"
        assert route.waitlist_penalty == 0.0

    row = format_route_row(avl_routes[0])
    assert row[8] == avl_routes[0].transit_leg.availability.raw_label
    assert status_tag_for(avl_routes[0].transit_leg.availability) == "avl"
    assert "First-Mile" in format_route_breakdown(avl_routes[0])

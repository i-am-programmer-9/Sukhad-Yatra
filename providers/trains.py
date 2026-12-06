"""Train transit provider interfaces, pan-India date-aware mock data, and RapidAPI stub."""

from __future__ import annotations

import hashlib
import os
from datetime import date, timedelta
from typing import Protocol

from config import TRAIN_BOOKING_WINDOW_DAYS, haversine_km
from models import AvailabilityStatus, Hub, TransitLeg


class TrainProvider(Protocol):
    """Interface for querying train schedules, fares, and seat availability."""

    def search_trains(
        self,
        origin_hub: Hub,
        dest_hub: Hub,
        travel_date: date,
    ) -> list[TransitLeg]:
        """Return candidate train legs from an origin rail hub to a destination rail hub."""
        ...


def _date_adjusted_availability(
    days_ahead: int,
    short_term: AvailabilityStatus,
    mid_term: AvailabilityStatus,
    advance: AvailabilityStatus,
) -> AvailabilityStatus:
    """Return realistic availability scaled by how far ahead the user books."""
    if days_ahead <= 5:
        return short_term
    if days_ahead <= 21:
        return mid_term
    return advance


def _format_hhmm(minutes_from_midnight: int) -> str:
    """Format total minutes into HH:MM wrap-around clock notation."""
    mins = minutes_from_midnight % (24 * 60)
    return f"{mins // 60:02d}:{mins % 60:02d}"


def _pair_seed(origin_code: str, dest_code: str) -> int:
    """Deterministic integer seed for repeatable mock corridor generation."""
    digest = hashlib.sha256(f"{origin_code}:{dest_code}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16)


class MockTrainProvider:
    """Provides curated Ropar-Lucknow corridor trains plus pan-India fallback schedules."""

    def search_trains(
        self,
        origin_hub: Hub,
        dest_hub: Hub,
        travel_date: date,
        reference_date: date | None = None,
    ) -> list[TransitLeg]:
        """Return mock train options within the 60-day Indian Railways ARP window."""
        if origin_hub.mode != "rail" or dest_hub.mode != "rail":
            return []
        if origin_hub.code == dest_hub.code:
            return []

        today = reference_date or date.today()
        days_ahead = (travel_date - today).days
        if days_ahead < 0 or days_ahead > TRAIN_BOOKING_WINDOW_DAYS:
            return []

        curated = self._curated_corridor_trains(origin_hub.code, dest_hub.code, days_ahead)
        if curated is not None:
            return curated

        return self._synthesize_corridor_trains(origin_hub, dest_hub, days_ahead)

    def _curated_corridor_trains(
        self,
        origin_code: str,
        dest_code: str,
        days_ahead: int,
    ) -> list[TransitLeg] | None:
        """Return realistic curated mock trains for the Punjab–UP corridor."""
        avl = AvailabilityStatus.available
        rac = AvailabilityStatus.rac
        wl = AvailabilityStatus.waitlist
        regret = AvailabilityStatus.regret

        def avail(
            short_term: AvailabilityStatus,
            mid_term: AvailabilityStatus,
            advance: AvailabilityStatus,
        ) -> AvailabilityStatus:
            return _date_adjusted_availability(days_ahead, short_term, mid_term, advance)

        catalog: dict[tuple[str, str], list[TransitLeg]] = {
            ("RPAR", "LKO"): [
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="12326",
                    service_name="Gurumukhi / Nangal Dam–LKO Link",
                    origin_hub_code="RPAR",
                    destination_code="LKO",
                    departure_time="07:45",
                    arrival_time="19:30",
                    duration_minutes=705,
                    cost_inr=465.0,
                    availability=avail(regret(), wl(22, "PQWL"), wl(6, "PQWL")),
                    cabin_or_class="SL",
                ),
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="12326",
                    service_name="Gurumukhi / Nangal Dam–LKO Link",
                    origin_hub_code="RPAR",
                    destination_code="LKO",
                    departure_time="07:45",
                    arrival_time="19:30",
                    duration_minutes=705,
                    cost_inr=1220.0,
                    availability=avail(wl(14, "PQWL"), rac(5), avl(18)),
                    cabin_or_class="3A",
                ),
            ],
            ("RPAR", "LJN"): [
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="14524",
                    service_name="Rupnagar–Lucknow Link Exp",
                    origin_hub_code="RPAR",
                    destination_code="LJN",
                    departure_time="20:10",
                    arrival_time="08:20",
                    duration_minutes=730,
                    cost_inr=1890.0,
                    availability=avail(rac(4), avl(7), avl(15)),
                    cabin_or_class="2A",
                ),
            ],
            ("SIR", "LKO"): [
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="13006",
                    service_name="Amritsar–Howrah Mail",
                    origin_hub_code="SIR",
                    destination_code="LKO",
                    departure_time="22:08",
                    arrival_time="10:35",
                    duration_minutes=747,
                    cost_inr=420.0,
                    availability=avail(regret(), wl(24, "RLWL"), rac(6)),
                    cabin_or_class="SL",
                ),
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="13308",
                    service_name="Ganga Sutlej Express",
                    origin_hub_code="SIR",
                    destination_code="LKO",
                    departure_time="20:42",
                    arrival_time="10:15",
                    duration_minutes=813,
                    cost_inr=1135.0,
                    availability=avail(wl(11, "RLWL"), avl(16), avl(38)),
                    cabin_or_class="3A",
                ),
            ],
            ("SIR", "BBK"): [
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="13308",
                    service_name="Ganga Sutlej Express",
                    origin_hub_code="SIR",
                    destination_code="BBK",
                    departure_time="20:42",
                    arrival_time="11:08",
                    duration_minutes=866,
                    cost_inr=1165.0,
                    availability=avail(wl(8, "RLWL"), avl(14), avl(31)),
                    cabin_or_class="3A",
                ),
            ],
            ("CDG", "LKO"): [
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="12232",
                    service_name="Chandigarh–Lucknow SF Exp",
                    origin_hub_code="CDG",
                    destination_code="LKO",
                    departure_time="21:05",
                    arrival_time="07:20",
                    duration_minutes=615,
                    cost_inr=435.0,
                    availability=avail(wl(38, "GNWL"), wl(16, "GNWL"), avl(74)),
                    cabin_or_class="SL",
                ),
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="12232",
                    service_name="Chandigarh–Lucknow SF Exp",
                    origin_hub_code="CDG",
                    destination_code="LKO",
                    departure_time="21:05",
                    arrival_time="07:20",
                    duration_minutes=615,
                    cost_inr=1180.0,
                    availability=avail(avl(9), avl(24), avl(52)),
                    cabin_or_class="3A",
                ),
            ],
            ("CDG", "LJN"): [
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="15012",
                    service_name="Chandigarh–Lucknow Jn Exp",
                    origin_hub_code="CDG",
                    destination_code="LJN",
                    departure_time="17:15",
                    arrival_time="04:20",
                    duration_minutes=665,
                    cost_inr=1140.0,
                    availability=avail(wl(8, "GNWL"), rac(3), avl(31)),
                    cabin_or_class="3A",
                ),
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="15012",
                    service_name="Chandigarh–Lucknow Jn Exp",
                    origin_hub_code="CDG",
                    destination_code="LJN",
                    departure_time="17:15",
                    arrival_time="04:20",
                    duration_minutes=665,
                    cost_inr=1760.0,
                    availability=avail(avl(5), avl(11), avl(21)),
                    cabin_or_class="2A",
                ),
            ],
            ("RPJ", "LKO"): [
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="13006",
                    service_name="Amritsar–Howrah Mail",
                    origin_hub_code="RPJ",
                    destination_code="LKO",
                    departure_time="22:32",
                    arrival_time="10:35",
                    duration_minutes=723,
                    cost_inr=1120.0,
                    availability=avail(wl(9, "RLWL"), avl(15), avl(42)),
                    cabin_or_class="3A",
                ),
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="12332",
                    service_name="Himgiri SF Express",
                    origin_hub_code="RPJ",
                    destination_code="LKO",
                    departure_time="04:55",
                    arrival_time="14:20",
                    duration_minutes=565,
                    cost_inr=1710.0,
                    availability=avail(avl(4), avl(9), avl(18)),
                    cabin_or_class="2A",
                ),
            ],
            ("RPJ", "AYC"): [
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="14650",
                    service_name="Saryu Yamuna Express",
                    origin_hub_code="RPJ",
                    destination_code="AYC",
                    departure_time="16:45",
                    arrival_time="08:30",
                    duration_minutes=945,
                    cost_inr=1240.0,
                    availability=avail(wl(7, "RLWL"), avl(13), avl(34)),
                    cabin_or_class="3A",
                ),
            ],
            ("LDH", "LKO"): [
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="12238",
                    service_name="Begampura SF Express",
                    origin_hub_code="LDH",
                    destination_code="LKO",
                    departure_time="19:25",
                    arrival_time="05:50",
                    duration_minutes=625,
                    cost_inr=1210.0,
                    availability=avail(avl(11), avl(29), avl(56)),
                    cabin_or_class="3A",
                ),
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="13152",
                    service_name="Jammu Tawi–Kolkata Exp",
                    origin_hub_code="LDH",
                    destination_code="LKO",
                    departure_time="02:05",
                    arrival_time="14:55",
                    duration_minutes=770,
                    cost_inr=430.0,
                    availability=avail(wl(31, "GNWL"), wl(12, "GNWL"), avl(62)),
                    cabin_or_class="SL",
                ),
            ],
            ("LDH", "CNB"): [
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="15708",
                    service_name="Amrapali Express",
                    origin_hub_code="LDH",
                    destination_code="CNB",
                    departure_time="09:40",
                    arrival_time="22:15",
                    duration_minutes=755,
                    cost_inr=1170.0,
                    availability=avail(avl(10), avl(22), avl(47)),
                    cabin_or_class="3A",
                ),
            ],
            ("PTA", "LKO"): [
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="14816",
                    service_name="Patiala–Lucknow Link Exp",
                    origin_hub_code="PTA",
                    destination_code="LKO",
                    departure_time="18:50",
                    arrival_time="06:40",
                    duration_minutes=710,
                    cost_inr=1150.0,
                    availability=avail(wl(12, "PQWL"), wl(4, "PQWL"), avl(24)),
                    cabin_or_class="3A",
                ),
            ],
            ("UMB", "LKO"): [
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="12232",
                    service_name="Chandigarh–Lucknow SF Exp",
                    origin_hub_code="UMB",
                    destination_code="LKO",
                    departure_time="21:55",
                    arrival_time="07:20",
                    duration_minutes=565,
                    cost_inr=1090.0,
                    availability=avail(avl(12), avl(31), avl(58)),
                    cabin_or_class="3A",
                ),
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="13152",
                    service_name="Jammu Tawi–Kolkata Exp",
                    origin_hub_code="UMB",
                    destination_code="LKO",
                    departure_time="04:15",
                    arrival_time="14:55",
                    duration_minutes=640,
                    cost_inr=395.0,
                    availability=avail(regret(), wl(28, "GNWL"), wl(7, "GNWL")),
                    cabin_or_class="SL",
                ),
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="12332",
                    service_name="Himgiri SF Express",
                    origin_hub_code="UMB",
                    destination_code="LKO",
                    departure_time="05:25",
                    arrival_time="14:20",
                    duration_minutes=535,
                    cost_inr=1690.0,
                    availability=avail(avl(6), avl(12), avl(23)),
                    cabin_or_class="2A",
                ),
            ],
            ("UMB", "CNB"): [
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="12312",
                    service_name="Netaji Express",
                    origin_hub_code="UMB",
                    destination_code="CNB",
                    departure_time="02:20",
                    arrival_time="13:45",
                    duration_minutes=685,
                    cost_inr=1080.0,
                    availability=avail(avl(7), avl(19), avl(41)),
                    cabin_or_class="3A",
                ),
            ],
            ("UMB", "ON"): [
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="14218",
                    service_name="Unchahar Express",
                    origin_hub_code="UMB",
                    destination_code="ON",
                    departure_time="17:35",
                    arrival_time="05:10",
                    duration_minutes=695,
                    cost_inr=1040.0,
                    availability=avail(rac(5), avl(15), avl(38)),
                    cabin_or_class="3A",
                ),
            ],
            ("UMB", "BBK"): [
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="13152",
                    service_name="Jammu Tawi–Kolkata Exp",
                    origin_hub_code="UMB",
                    destination_code="BBK",
                    departure_time="04:15",
                    arrival_time="16:05",
                    duration_minutes=710,
                    cost_inr=1120.0,
                    availability=avail(wl(10, "RLWL"), avl(14), avl(32)),
                    cabin_or_class="3A",
                ),
            ],
            ("UMB", "AYC"): [
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id="13308",
                    service_name="Ganga Sutlej Express",
                    origin_hub_code="UMB",
                    destination_code="AYC",
                    departure_time="22:25",
                    arrival_time="13:20",
                    duration_minutes=895,
                    cost_inr=1195.0,
                    availability=avail(wl(9, "RLWL"), avl(11), avl(29)),
                    cabin_or_class="3A",
                ),
            ],
        }

        key = (origin_code, dest_code)
        if key in catalog:
            return [leg.model_copy() for leg in catalog[key]]

        # Avoid generating duplicate synthetic options for Ropar -> Lucknow regional pairs
        # that weren't directly served unless they connect major junctions elsewhere
        ropar_codes = {"RPAR", "SIR", "CDG", "KLK", "RPJ", "LDH", "PTA", "UMB"}
        lucknow_codes = {"LKO", "LJN", "BBK", "ON", "CNB", "RBL", "AYC", "AY", "STP"}
        if origin_code in ropar_codes and dest_code in lucknow_codes:
            return []
        return None

    def _synthesize_corridor_trains(
        self,
        origin_hub: Hub,
        dest_hub: Hub,
        days_ahead: int,
    ) -> list[TransitLeg]:
        """Generate realistic pan-India mock train options from inter-hub distance."""
        straight_km = haversine_km(
            (origin_hub.latitude, origin_hub.longitude),
            (dest_hub.latitude, dest_hub.longitude),
        )
        if straight_km < 35.0 or straight_km > 3600.0:
            return []

        rail_km = straight_km * 1.18
        seed = _pair_seed(origin_hub.code, dest_hub.code)
        dep_min = (6 + (seed % 16)) * 60 + ((seed >> 4) % 4) * 15
        sf_minutes = max(60, round((rail_km / 66.0) * 60))
        exp_minutes = max(75, round((rail_km / 56.0) * 60))

        train_num_sf = 12010 + (seed % 890)
        train_num_exp = 14010 + ((seed >> 3) % 890)

        sl_fare = round(max(145.0, 110.0 + rail_km * 0.56), 0)
        ac3_fare = round(max(450.0, 320.0 + rail_km * 1.48), 0)
        ac2_fare = round(max(720.0, 480.0 + rail_km * 2.15), 0)

        is_major_pair = origin_hub.tier == "major" and dest_hub.tier == "major"
        quota = "GNWL" if is_major_pair else "RLWL"

        ac3_seats_short = 6 + (seed % 9)
        ac3_seats_mid = 16 + (seed % 14)
        ac3_seats_adv = 32 + (seed % 22)
        sl_seats_adv = 48 + (seed % 42)
        ac2_seats = min(24, 5 + (seed % 6) + days_ahead // 4)

        legs = [
            TransitLeg(
                mode="rail",
                operator="Indian Railways",
                service_id=str(train_num_sf),
                service_name=f"{origin_hub.city}–{dest_hub.city} SF Exp",
                origin_hub_code=origin_hub.code,
                destination_code=dest_hub.code,
                departure_time=_format_hhmm(dep_min),
                arrival_time=_format_hhmm(dep_min + sf_minutes),
                duration_minutes=sf_minutes,
                cost_inr=ac3_fare,
                availability=_date_adjusted_availability(
                    days_ahead,
                    AvailabilityStatus.waitlist(6, quota)
                    if not is_major_pair
                    else AvailabilityStatus.available(ac3_seats_short),
                    AvailabilityStatus.available(ac3_seats_mid),
                    AvailabilityStatus.available(ac3_seats_adv),
                ),
                cabin_or_class="3A",
            ),
            TransitLeg(
                mode="rail",
                operator="Indian Railways",
                service_id=str(train_num_exp),
                service_name=f"{origin_hub.city}–{dest_hub.city} Express",
                origin_hub_code=origin_hub.code,
                destination_code=dest_hub.code,
                departure_time=_format_hhmm(dep_min + 210),
                arrival_time=_format_hhmm(dep_min + 210 + exp_minutes),
                duration_minutes=exp_minutes,
                cost_inr=sl_fare,
                availability=_date_adjusted_availability(
                    days_ahead,
                    AvailabilityStatus.regret()
                    if not is_major_pair
                    else AvailabilityStatus.waitlist(26, quota),
                    AvailabilityStatus.waitlist(12, quota),
                    AvailabilityStatus.available(sl_seats_adv),
                ),
                cabin_or_class="SL",
            ),
        ]

        if is_major_pair:
            legs.append(
                TransitLeg(
                    mode="rail",
                    operator="Indian Railways",
                    service_id=str(train_num_sf),
                    service_name=f"{origin_hub.city}–{dest_hub.city} SF Exp",
                    origin_hub_code=origin_hub.code,
                    destination_code=dest_hub.code,
                    departure_time=_format_hhmm(dep_min),
                    arrival_time=_format_hhmm(dep_min + sf_minutes),
                    duration_minutes=sf_minutes,
                    cost_inr=ac2_fare,
                    availability=AvailabilityStatus.available(ac2_seats),
                    cabin_or_class="2A",
                )
            )
        return legs


class RapidAPITrainProvider:
    """Skeleton adapter for live Indian Railways data via RapidAPI."""

    def __init__(
        self,
        api_key: str | None = None,
        api_host: str | None = None,
    ) -> None:
        self.api_key = api_key or os.getenv("RAPIDAPI_KEY", "")
        self.api_host = api_host or os.getenv("RAPIDAPI_HOST", "irctc1.p.rapidapi.com")

    def search_trains(
        self,
        origin_hub: Hub,
        dest_hub: Hub,
        travel_date: date,
    ) -> list[TransitLeg]:
        """Query RapidAPI train-between-stations and seat-availability endpoints."""
        if not self.api_key:
            raise RuntimeError(
                "RAPIDAPI_KEY is not configured. Set USE_MOCK_PROVIDERS=true or add your key in .env."
            )
        raise NotImplementedError(
            f"Live RapidAPI integration ({self.api_host}) is not implemented yet "
            f"for {origin_hub.code}->{dest_hub.code}. "
            "Use MockTrainProvider with USE_MOCK_PROVIDERS=true for scoring tests."
        )

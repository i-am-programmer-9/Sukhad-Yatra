"""Local SQLite Indian Railways schedule, route, and fare estimator (data/railways.db)."""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

from config import RAILWAYS_DB_PATH, haversine_km


def _minutes_to_hhmm(minutes: int | None) -> str:
    """Format minutes since midnight to 'HH:MM'."""
    if minutes is None:
        return "00:00"
    mins = minutes % (24 * 60)
    return f"{mins // 60:02d}:{mins % 60:02d}"


def infer_classes_for_train_type(train_type: str) -> list[str]:
    """Infer supported reserved coach classes from the Indian Railways train type."""
    t = (train_type or "").strip().lower()
    if t in {"raj", "drnt"}:
        return ["3A", "2A", "1A"]
    if t in {"shtb", "vb"}:
        return ["CC", "EC"]
    if t == "jshtb":
        return ["CC", "2S"]
    if t == "gr":
        return ["3A", "CC"]
    return ["3A", "SL", "2A", "1A"]


def estimate_irctc_fare(
    class_code: str,
    distance_km: float,
    train_type: str = "Exp",
) -> float:
    """Estimate IRCTC reserved ticket fare (INR) from distance slabs and train type."""
    km = max(50.0, float(distance_km))
    cls = class_code.strip().upper()
    t = (train_type or "").strip().lower()

    is_sf = t in {"sf", "raj", "drnt", "shtb", "jshtb", "skr", "vb", "gr"}
    sf_low = 30.0 if is_sf else 0.0
    sf_ac = 45.0 if is_sf else 0.0

    if cls == "2S":
        fare = max(45.0, 28.0 + 0.34 * km + 15.0 + (15.0 if is_sf else 0.0))
    elif cls == "SL":
        fare = max(145.0, 95.0 + 0.50 * km + 20.0 + sf_low)
    elif cls == "3E":
        fare = max(380.0, (190.0 + 1.24 * km + 40.0 + sf_ac) * 1.05)
    elif cls == "3A":
        fare = max(440.0, (220.0 + 1.38 * km + 40.0 + sf_ac) * 1.05)
    elif cls == "2A":
        fare = max(650.0, (310.0 + 2.02 * km + 50.0 + sf_ac) * 1.05)
    elif cls == "1A":
        fare = max(1150.0, (520.0 + 3.45 * km + 60.0 + (75.0 if is_sf else 0.0)) * 1.05)
    elif cls == "CC":
        fare = max(260.0, (140.0 + 1.35 * km + 40.0 + sf_ac) * 1.05)
    elif cls == "EC":
        fare = max(580.0, (280.0 + 2.65 * km + 60.0 + (75.0 if is_sf else 0.0)) * 1.05)
    else:
        fare = max(250.0, 150.0 + 1.20 * km)

    if t == "gr" and cls == "3A":
        fare *= 0.72
    elif t in {"raj", "shtb", "drnt", "vb"}:
        fare *= 1.22

    return float(round(fare / 5.0) * 5)


class LocalRailwayCatalog:
    """Queries data/railways.db for direct trains, timings, running days, and distances."""

    def __init__(self, db_path: Path = RAILWAYS_DB_PATH) -> None:
        self.db_path = Path(db_path)

    def is_available(self) -> bool:
        """Return True if the local railways.db SQLite file exists."""
        return self.db_path.is_file()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)

    def station_coords(self, station_code: str) -> tuple[float, float] | None:
        """Look up (lat, lon) for a station code in railways.db."""
        if not self.is_available():
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT latitude, longitude FROM stations WHERE code = ?",
                (station_code.strip().upper(),),
            ).fetchone()
        if row and row[0] is not None and row[1] is not None:
            return (float(row[0]), float(row[1]))
        return None

    def find_trains(
        self,
        origin_code: str,
        dest_code: str,
        travel_date: date,
        max_results: int = 6,
        reserved_only: bool = True,
    ) -> list[dict[str, Any]]:
        """Find direct trains operating between origin_code and dest_code on travel_date."""
        if not self.is_available():
            return []

        o_code = origin_code.strip().upper()
        d_code = dest_code.strip().upper()
        boarding_weekday = travel_date.weekday()

        sql = """
            SELECT
                t.train_number,
                t.train_name,
                t.train_type,
                t.distance_km AS train_total_km,
                t.running_mask,
                s1.departure_min,
                s1.arrival_min AS orig_arr_min,
                s1.journey_day AS orig_day,
                s1.distance_km AS orig_km,
                s2.arrival_min,
                s2.departure_min AS dest_dep_min,
                s2.journey_day AS dest_day,
                s2.distance_km AS dest_km
            FROM stops s1
            JOIN stops s2
                ON s1.train_number = s2.train_number
               AND s1.sequence < s2.sequence
            JOIN trains t
                ON t.train_number = s1.train_number
            WHERE s1.station_code = ?
              AND s2.station_code = ?
        """
        if reserved_only:
            sql += " AND t.is_reserved = 1"

        with self._connect() as conn:
            rows = conn.execute(sql, (o_code, d_code)).fetchall()

        if not rows:
            return []

        o_coords = self.station_coords(o_code)
        d_coords = self.station_coords(d_code)
        fallback_rail_km = (
            round(haversine_km(o_coords, d_coords) * 1.18)
            if o_coords and d_coords
            else 500
        )

        results: list[dict[str, Any]] = []
        for row in rows:
            (
                train_no,
                train_name,
                train_type,
                _train_total_km,
                running_mask,
                orig_dep,
                orig_arr,
                orig_day,
                orig_km,
                dest_arr,
                dest_dep,
                dest_day,
                dest_km,
            ) = row

            source_weekday = (boarding_weekday - (max(1, int(orig_day)) - 1)) % 7
            if not (int(running_mask) & (1 << source_weekday)):
                continue

            dep_min = orig_dep if orig_dep is not None else orig_arr
            arr_min = dest_arr if dest_arr is not None else dest_dep
            if dep_min is None or arr_min is None:
                continue

            day_diff = max(0, int(dest_day) - int(orig_day))
            duration_min = day_diff * 1440 + (int(arr_min) - int(dep_min))
            if duration_min <= 0:
                duration_min += 1440

            seg_km = int(dest_km) - int(orig_km)
            if seg_km <= 0:
                seg_km = fallback_rail_km

            results.append(
                {
                    "train_no": str(train_no),
                    "train_name": str(train_name),
                    "train_type": str(train_type),
                    "from_code": o_code,
                    "to_code": d_code,
                    "dep_time": _minutes_to_hhmm(dep_min),
                    "arr_time": _minutes_to_hhmm(arr_min),
                    "duration_minutes": duration_min,
                    "distance_km": seg_km,
                    "classes": infer_classes_for_train_type(str(train_type)),
                }
            )

        # Fastest trains first so API availability checks focus on best candidates
        results.sort(key=lambda item: (item["duration_minutes"], item["train_no"]))
        if max_results > 0:
            return results[:max_results]
        return results

    def pair_train_counts(
        self,
        origin_codes: list[str],
        dest_codes: list[str],
    ) -> dict[tuple[str, str], int]:
        """Count known direct trains between origin and destination stations in railways.db."""
        o_list = sorted({c.strip().upper() for c in origin_codes if c.strip()})
        d_list = sorted({c.strip().upper() for c in dest_codes if c.strip()})
        if not self.is_available() or not o_list or not d_list:
            return {}
        o_ph = ",".join("?" * len(o_list))
        d_ph = ",".join("?" * len(d_list))
        query = f"""
            SELECT a.station_code, b.station_code, COUNT(DISTINCT a.train_number)
            FROM stops a
            JOIN stops b
              ON a.train_number = b.train_number
             AND a.sequence < b.sequence
            WHERE a.station_code IN ({o_ph})
              AND b.station_code IN ({d_ph})
            GROUP BY a.station_code, b.station_code
        """
        with self._connect() as conn:
            rows = conn.execute(query, (*o_list, *d_list)).fetchall()
        return {(str(r[0]), str(r[1])): int(r[2]) for r in rows}


def get_catalog_pair_counts(
    origin_codes: list[str],
    dest_codes: list[str],
    db_path: Path = RAILWAYS_DB_PATH,
) -> dict[tuple[str, str], int]:
    """Return known (origin, dest) direct train counts if railways.db is present."""
    catalog = LocalRailwayCatalog(db_path=db_path)
    if not catalog.is_available():
        return {}
    return catalog.pair_train_counts(origin_codes, dest_codes)

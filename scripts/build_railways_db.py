"""Import Indian Railways stations, trains, and schedules JSON into data/railways.db."""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "railways.db"

_WEEKDAY_KEYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
_UNRESERVED_TYPES = {"pass", "demu", "memu", "emu", "dmu", "mmts", "toy", "suburban"}


def _time_to_minutes(raw_time: str | None) -> int | None:
    """Parse 'HH:MM:SS' or 'HH:MM' into minutes since midnight."""
    if not raw_time:
        return None
    parts = raw_time.strip().split(":")
    if len(parts) < 2:
        return None
    try:
        hour = int(parts[0]) % 24
        minute = int(parts[1]) % 60
        return hour * 60 + minute
    except ValueError:
        return None


def _running_mask(running_days: dict[str, bool] | None) -> int:
    """Encode MON..SUN booleans into a 7-bit mask (Mon=1<<0 .. Sun=1<<6)."""
    if not isinstance(running_days, dict) or not running_days:
        return 0b1111111
    mask = 0
    for idx, key in enumerate(_WEEKDAY_KEYS):
        if running_days.get(key, False):
            mask |= 1 << idx
    return mask or 0b1111111


def build_database(
    stations_json: Path,
    trains_json: Path,
    db_path: Path = DEFAULT_DB_PATH,
) -> tuple[int, int, int]:
    """Build SQLite railways.db from stations.json and trains.json."""
    stations_raw = json.loads(stations_json.read_text(encoding="utf-8"))
    trains_raw = json.loads(trains_json.read_text(encoding="utf-8"))

    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        conn.executescript(
            """
            CREATE TABLE stations (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                state TEXT NOT NULL,
                zone TEXT NOT NULL,
                latitude REAL,
                longitude REAL
            );

            CREATE TABLE trains (
                train_number TEXT PRIMARY KEY,
                train_name TEXT NOT NULL,
                train_type TEXT NOT NULL,
                source_code TEXT NOT NULL,
                dest_code TEXT NOT NULL,
                distance_km INTEGER NOT NULL,
                running_mask INTEGER NOT NULL,
                is_reserved INTEGER NOT NULL
            );

            CREATE TABLE stops (
                train_number TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                station_code TEXT NOT NULL,
                station_name TEXT NOT NULL,
                arrival_min INTEGER,
                departure_min INTEGER,
                journey_day INTEGER NOT NULL,
                distance_km INTEGER NOT NULL,
                PRIMARY KEY (train_number, sequence)
            );
            """
        )

        station_rows: list[tuple[str, str, str, str, float | None, float | None]] = []
        seen_stations: set[str] = set()
        for st in stations_raw:
            code = str(st.get("code") or "").strip().upper()
            if not code or code.startswith(("XX-", "YY-")) or code in seen_stations:
                continue
            seen_stations.add(code)
            coords = st.get("coordinates") or {}
            lat = coords.get("latitude")
            lon = coords.get("longitude")
            if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)) or (lat == 0 and lon == 0):
                lat_val, lon_val = None, None
            else:
                lat_val, lon_val = float(lat), float(lon)
            station_rows.append(
                (
                    code,
                    str(st.get("name") or code).strip(),
                    str(st.get("state") or "").strip(),
                    str(st.get("zone") or "").strip(),
                    lat_val,
                    lon_val,
                )
            )

        conn.executemany(
            "INSERT INTO stations (code, name, state, zone, latitude, longitude) VALUES (?, ?, ?, ?, ?, ?)",
            station_rows,
        )

        train_rows: list[tuple[str, str, str, str, str, int, int, int]] = []
        stop_rows: list[tuple[str, int, str, str, int | None, int | None, int, int]] = []
        seen_trains: set[str] = set()

        for tr in trains_raw:
            train_no = str(tr.get("trainNumber") or "").strip()
            if not train_no or train_no in seen_trains:
                continue
            route = tr.get("completeOrderedRoute") or []
            if len(route) < 2:
                continue
            seen_trains.add(train_no)

            train_type = str(tr.get("type") or "Exp").strip()
            is_reserved = 0 if train_type.lower() in _UNRESERVED_TYPES else 1
            source = tr.get("source") or {}
            dest = tr.get("destination") or {}

            train_rows.append(
                (
                    train_no,
                    str(tr.get("trainName") or f"Train {train_no}").strip(),
                    train_type,
                    str(source.get("code") or route[0].get("stationCode") or "").strip().upper(),
                    str(dest.get("code") or route[-1].get("stationCode") or "").strip().upper(),
                    int(tr.get("overallDistanceKm") or 0),
                    _running_mask(tr.get("runningDays")),
                    is_reserved,
                )
            )

            seen_seqs: set[int] = set()
            for idx, stop in enumerate(route, start=1):
                seq = int(stop.get("sequence") or idx)
                while seq in seen_seqs:
                    seq += 1
                seen_seqs.add(seq)
                stop_rows.append(
                    (
                        train_no,
                        seq,
                        str(stop.get("stationCode") or "").strip().upper(),
                        str(stop.get("stationName") or "").strip(),
                        _time_to_minutes(stop.get("arrivalTime")),
                        _time_to_minutes(stop.get("departureTime")),
                        max(1, int(stop.get("journeyDay") or 1)),
                        int(stop.get("distance") or 0),
                    )
                )

        conn.executemany(
            """
            INSERT INTO trains (
                train_number, train_name, train_type, source_code, dest_code,
                distance_km, running_mask, is_reserved
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            train_rows,
        )
        conn.executemany(
            """
            INSERT INTO stops (
                train_number, sequence, station_code, station_name,
                arrival_min, departure_min, journey_day, distance_km
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            stop_rows,
        )

        conn.execute(
            "CREATE INDEX idx_stops_station_train ON stops (station_code, train_number, sequence)"
        )
        conn.execute("CREATE INDEX idx_trains_reserved ON trains (is_reserved)")
        conn.commit()
        return len(station_rows), len(train_rows), len(stop_rows)
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Build data/railways.db from JSON dumps.")
    parser.add_argument("--stations", type=Path, required=True, help="Path to stations.json")
    parser.add_argument("--trains", type=Path, required=True, help="Path to trains.json")
    parser.add_argument("--out", type=Path, default=DEFAULT_DB_PATH, help="Output SQLite DB path")
    args = parser.parse_args()

    st_cnt, tr_cnt, stop_cnt = build_database(args.stations, args.trains, args.out)
    print(f"Built {args.out}: {st_cnt} stations, {tr_cnt} trains, {stop_cnt} stops.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

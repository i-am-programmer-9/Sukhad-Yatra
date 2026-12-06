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

LEGACY_STATION_CODE_MAP: dict[str, tuple[str, str]] = {
    "SBI": ("SBIB", "SABARMATI BG"),
    "SBT": ("SBIB", "SABARMATI BG"),
    "ADIJ": ("ADI", "AHMEDABAD JN"),
    "JHS": ("VGLJ", "VIRANGANA LAKSHMIBAI JHANSI"),
    "ALD": ("PRYJ", "PRAYAGRAJ JN"),
    "MGS": ("DDU", "PT. DD UPADHYAYA JN"),
    "HBJ": ("RKMP", "RANI KAMALAPATI"),
    "FD": ("AYC", "AYODHYA CANTT"),
    "CSTM": ("CSMT", "CHHATRAPATI SHIVAJI MAHARAJ TERMINUS"),
    "BCT": ("MMCT", "MUMBAI CENTRAL"),
    "MUV": ("BSBS", "BANARAS"),
}

_NON_PASSENGER_CODES = {"SBTF", "SBTA", "SBIC", "SBID", "SBIS"}
_NON_PASSENGER_TOKENS = (
    "CABIN",
    "YARD",
    "SIDING",
    "GOODS",
    "WORKSHOP",
    "BLOCK HUT",
    "OUTER",
    "LOCOMOTIVE",
    "CARRIAGE",
)


def is_non_passenger_station(code: str, name: str) -> bool:
    """Return True if station code/name represents an operational yard/cabin rather than passenger stop."""
    c = code.strip().upper()
    n = name.strip().upper()
    if c in _NON_PASSENGER_CODES:
        return True
    return any(tok in n for tok in _NON_PASSENGER_TOKENS)


def normalize_station_entry(code: str, name: str) -> tuple[str, str]:
    """Map legacy IRCTC station codes to modern active codes."""
    c = code.strip().upper()
    if c in LEGACY_STATION_CODE_MAP:
        return LEGACY_STATION_CODE_MAP[c]
    return c, name.strip()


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
            raw_code = str(st.get("code") or "").strip().upper()
            raw_name = str(st.get("name") or raw_code).strip()
            if not raw_code or raw_code.startswith(("XX-", "YY-")):
                continue
            if is_non_passenger_station(raw_code, raw_name):
                continue
            code, name = normalize_station_entry(raw_code, raw_name)
            if code in seen_stations:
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
                    name,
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

            raw_src = str(source.get("code") or route[0].get("stationCode") or "").strip().upper()
            raw_dst = str(dest.get("code") or route[-1].get("stationCode") or "").strip().upper()
            src_code, _ = normalize_station_entry(raw_src, raw_src)
            dst_code, _ = normalize_station_entry(raw_dst, raw_dst)
            train_rows.append(
                (
                    train_no,
                    str(tr.get("trainName") or f"Train {train_no}").strip(),
                    train_type,
                    src_code,
                    dst_code,
                    int(tr.get("overallDistanceKm") or 0),
                    _running_mask(tr.get("runningDays")),
                    is_reserved,
                )
            )

            seen_seqs: set[int] = set()
            for idx, stop in enumerate(route, start=1):
                raw_sc = str(stop.get("stationCode") or "").strip().upper()
                raw_sn = str(stop.get("stationName") or "").strip()
                if not raw_sc or is_non_passenger_station(raw_sc, raw_sn):
                    continue
                sc, sn = normalize_station_entry(raw_sc, raw_sn)
                seq = int(stop.get("sequence") or idx)
                while seq in seen_seqs:
                    seq += 1
                seen_seqs.add(seq)
                stop_rows.append(
                    (
                        train_no,
                        seq,
                        sc,
                        sn,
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


def sanitize_database(db_path: Path = DEFAULT_DB_PATH) -> tuple[int, int, int]:
    """Remove yard/cabin/0-stop rows and upgrade legacy IRCTC station codes in railways.db."""
    conn = sqlite3.connect(str(db_path))
    try:
        removed_facilities = 0
        all_stations = conn.execute("SELECT code, name FROM stations").fetchall()
        bad_codes = [c for c, n in all_stations if is_non_passenger_station(str(c), str(n))]
        if bad_codes:
            ph = ",".join("?" * len(bad_codes))
            conn.execute(f"DELETE FROM stops WHERE station_code IN ({ph})", bad_codes)
            removed_facilities = conn.execute(
                f"DELETE FROM stations WHERE code IN ({ph})", bad_codes
            ).rowcount

        migrated_targets: list[str] = []
        for old_code, (new_code, new_name) in LEGACY_STATION_CODE_MAP.items():
            migrated_targets.append(new_code)
            existing_old = conn.execute(
                "SELECT state, zone, latitude, longitude FROM stations WHERE code = ?",
                (old_code,),
            ).fetchone()
            if existing_old:
                has_new = conn.execute(
                    "SELECT 1 FROM stations WHERE code = ?", (new_code,)
                ).fetchone()
                if not has_new:
                    conn.execute(
                        "INSERT INTO stations (code, name, state, zone, latitude, longitude) VALUES (?, ?, ?, ?, ?, ?)",
                        (new_code, new_name, existing_old[0], existing_old[1], existing_old[2], existing_old[3]),
                    )
                conn.execute("DELETE FROM stations WHERE code = ?", (old_code,))
            conn.execute(
                "UPDATE stops SET station_code = ?, station_name = ? WHERE station_code = ?",
                (new_code, new_name, old_code),
            )
            conn.execute("UPDATE trains SET source_code = ? WHERE source_code = ?", (new_code, old_code))
            conn.execute("UPDATE trains SET dest_code = ? WHERE dest_code = ?", (new_code, old_code))

        # Deduplicate stops on trains that visited merged legacy aliases (e.g. SBI + SBT)
        if migrated_targets:
            t_ph = ",".join("?" * len(migrated_targets))
            conn.execute(
                f"""
                DELETE FROM stops
                WHERE station_code IN ({t_ph})
                  AND rowid NOT IN (
                      SELECT MIN(rowid) FROM stops WHERE station_code IN ({t_ph})
                      GROUP BY train_number, station_code
                  )
                """,
                (*migrated_targets, *migrated_targets),
            )

        removed_empty = conn.execute(
            "DELETE FROM stations WHERE NOT EXISTS (SELECT 1 FROM stops s WHERE s.station_code = stations.code)"
        ).rowcount
        conn.commit()
        conn.execute("VACUUM")
        remaining = conn.execute("SELECT COUNT(*) FROM stations").fetchone()[0]
        return removed_facilities, removed_empty, remaining
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Build or sanitize data/railways.db.")
    parser.add_argument("--stations", type=Path, help="Path to stations.json")
    parser.add_argument("--trains", type=Path, help="Path to trains.json")
    parser.add_argument("--out", type=Path, default=DEFAULT_DB_PATH, help="Output SQLite DB path")
    parser.add_argument(
        "--sanitize-existing",
        action="store_true",
        help="Remove yard/cabin/0-stop rows and upgrade legacy codes in existing --out DB",
    )
    args = parser.parse_args()

    if args.sanitize_existing:
        fac, emp, rem = sanitize_database(args.out)
        print(
            f"Sanitized {args.out}: removed {fac} yard/cabin stations and {emp} 0-stop stations; {rem} active stations remain."
        )
        return 0

    if not args.stations or not args.trains:
        parser.error("--stations and --trains are required unless --sanitize-existing is set.")

    st_cnt, tr_cnt, stop_cnt = build_database(args.stations, args.trains, args.out)
    fac, emp, rem = sanitize_database(args.out)
    print(f"Built {args.out}: {rem} active stations ({fac} cabins/yards, {emp} empty removed), {tr_cnt} trains, {stop_cnt} stops.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

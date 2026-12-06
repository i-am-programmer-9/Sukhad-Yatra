"""Hub and city directory providers backed by CSV data (with live API stub)."""

from __future__ import annotations

import csv
import os
from pathlib import Path
from typing import Protocol

from config import CITIES_CSV_PATH, HUBS_CSV_PATH
from models import CityLocation, Hub


class HubProvider(Protocol):
    """Interface for resolving Indian cities and loading rail/airport hubs."""

    def load_cities(self) -> list[CityLocation]:
        """Return all known cities."""
        ...

    def load_hubs(self) -> list[Hub]:
        """Return all known railway stations and airports."""
        ...

    def resolve_city(self, query: str) -> CityLocation:
        """Resolve a city name or alias to a CityLocation."""
        ...


class CSVHubProvider:
    """Loads Indian cities and transit hubs from CSV files under data/."""

    def __init__(
        self,
        cities_path: Path = CITIES_CSV_PATH,
        hubs_path: Path = HUBS_CSV_PATH,
    ) -> None:
        self.cities_path = cities_path
        self.hubs_path = hubs_path
        self._cities_cache: list[CityLocation] | None = None
        self._hubs_cache: list[Hub] | None = None

    def load_cities(self) -> list[CityLocation]:
        """Load and cache Indian cities from CSV."""
        if self._cities_cache is not None:
            return list(self._cities_cache)

        cities: list[CityLocation] = []
        with self.cities_path.open("r", encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                raw_aliases = row.get("aliases", "")
                aliases = [a.strip() for a in raw_aliases.split("|") if a.strip()]
                cities.append(
                    CityLocation(
                        name=row["city"].strip(),
                        state=row.get("state", "").strip(),
                        latitude=float(row["latitude"]),
                        longitude=float(row["longitude"]),
                        aliases=aliases,
                    )
                )
        self._cities_cache = cities
        return list(cities)

    def load_hubs(self) -> list[Hub]:
        """Load and cache Indian railway junctions and airports from CSV."""
        if self._hubs_cache is not None:
            return list(self._hubs_cache)

        hubs: list[Hub] = []
        with self.hubs_path.open("r", encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                hubs.append(
                    Hub(
                        code=row["code"].strip().upper(),
                        name=row["name"].strip(),
                        city=row["city"].strip(),
                        state=row.get("state", "").strip(),
                        mode=row["mode"].strip().lower(),  # type: ignore[arg-type]
                        tier=row.get("tier", "major").strip().lower(),
                        latitude=float(row["latitude"]),
                        longitude=float(row["longitude"]),
                    )
                )
        self._hubs_cache = hubs
        return list(hubs)

    def resolve_city(self, query: str) -> CityLocation:
        """Resolve a city name, alias, or hub city case-insensitively."""
        needle = query.strip().lower()
        if not needle:
            raise ValueError("City name cannot be empty.")

        cities = self.load_cities()
        for city in cities:
            candidates = [city.name.lower(), *(a.lower() for a in city.aliases)]
            if needle in candidates:
                return city

        # Partial prefix match fallback (e.g., 'beng' -> 'Bengaluru')
        matches = [
            city
            for city in cities
            if any(c.startswith(needle) for c in [city.name.lower(), *(a.lower() for a in city.aliases)])
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            names = ", ".join(m.name for m in matches[:5])
            raise ValueError(f"Ambiguous city {query!r}; did you mean one of: {names}?")

        raise ValueError(
            f"Unknown city {query!r}. Use --list-cities to see supported Indian cities."
        )


class AmadeusHubDiscoveryProvider:
    """Stub showing where Amadeus Airport Nearest Relevant API can augment CSV hubs."""

    def __init__(self, csv_fallback: CSVHubProvider | None = None) -> None:
        self.csv_fallback = csv_fallback or CSVHubProvider()
        self.client_id = os.getenv("AMADEUS_CLIENT_ID", "")

    def load_cities(self) -> list[CityLocation]:
        """Delegate city lookup to CSV gazetteer."""
        return self.csv_fallback.load_cities()

    def load_hubs(self) -> list[Hub]:
        """Return CSV hubs; live airport discovery can merge /v1/reference-data/locations/airports."""
        return self.csv_fallback.load_hubs()

    def resolve_city(self, query: str) -> CityLocation:
        """Delegate city resolution to CSV gazetteer."""
        return self.csv_fallback.resolve_city(query)

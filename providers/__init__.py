"""Provider exports and factory helpers for hubs, transfers, trains, and flights."""

from __future__ import annotations

from config import use_mock_providers
from providers.cache import DiskResponseCache
from providers.flights import FlightProvider, IgnavFlightProvider, MockFlightProvider
from providers.hubs import CSVHubProvider, HubProvider
from providers.railway_db import LocalRailwayCatalog
from providers.taxis import StandardFirstMileProvider, TaxiProvider
from providers.trains import IrctcDevTrainProvider, MockTrainProvider, TrainProvider


def get_hub_provider() -> HubProvider:
    """Return the active hub and city directory provider (CSV-backed by default)."""
    return CSVHubProvider()


def get_taxi_provider() -> TaxiProvider:
    """Return the active local transfer provider (standard Rs 4/km bus + auto estimate)."""
    return StandardFirstMileProvider()


def get_train_provider(force_mock: bool | None = None) -> TrainProvider:
    """Return mock or live irctc.dev train provider based on configuration."""
    mock = use_mock_providers() if force_mock is None else force_mock
    return MockTrainProvider() if mock else IrctcDevTrainProvider()


def get_flight_provider(force_mock: bool | None = None) -> FlightProvider:
    """Return mock or live Ignav flight provider based on configuration."""
    mock = use_mock_providers() if force_mock is None else force_mock
    return MockFlightProvider() if mock else IgnavFlightProvider()


__all__ = [
    "CSVHubProvider",
    "DiskResponseCache",
    "FlightProvider",
    "HubProvider",
    "IgnavFlightProvider",
    "IrctcDevTrainProvider",
    "LocalRailwayCatalog",
    "MockFlightProvider",
    "MockTrainProvider",
    "StandardFirstMileProvider",
    "TaxiProvider",
    "TrainProvider",
    "get_flight_provider",
    "get_hub_provider",
    "get_taxi_provider",
    "get_train_provider",
]

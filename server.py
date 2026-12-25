"""FastAPI backend serving the Sukhad Yatra web app, pan-India city search, and route optimizer."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import secrets
import threading
import time
from collections import OrderedDict, defaultdict, deque
from datetime import date
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from config import (
    CAPTCHA_ENABLED,
    CAPTCHA_INTERVAL_SEARCHES,
    CAPTCHA_TTL_SECONDS,
    CORS_ORIGINS,
    DEFAULT_DEST_RADIUS_KM,
    DEFAULT_DESTINATION_CITY,
    DEFAULT_ORIGIN_CITY,
    DEFAULT_ORIGIN_RADIUS_KM,
    FLIGHT_BOOKING_WINDOW_DAYS,
    LOCAL_TRANSFER_RATE_PER_KM,
    MAX_RAIL_PAIRS,
    MAX_TRAINS_TOTAL,
    MIN_SUPPORTED_APP_VERSION,
    OPTIMIZE_RESPONSE_CACHE_TTL_SECONDS,
    TRAIN_BOOKING_WINDOW_DAYS,
    WEB_DIR,
    haversine_km,
    use_mock_providers,
)
from models import PreferenceMode, TransportMode
from optimizer import filter_hubs_within_radius, optimize_routes
from providers import get_flight_provider, get_hub_provider, get_train_provider

load_dotenv()

logger = logging.getLogger(__name__)


def _redact_secrets(message: str) -> str:
    """Strip any configured secret env values from error details returned to clients."""
    redacted = message
    for env_key in ("IRCTC_DEV_API_KEY", "IGNAV_API_KEY", "APP_CLIENT_TOKEN"):
        secret = os.getenv(env_key, "").strip()
        if secret and len(secret) >= 4:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted[:300]


# Disable interactive Swagger docs in production
app = FastAPI(
    title="Sukhad Yatra API",
    version="2.0.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.add_middleware(GZipMiddleware, minimum_size=512)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials="*" not in CORS_ORIGINS,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-App-Token", "Accept"],
    expose_headers=["X-Cache"],
)


@app.middleware("http")
async def _security_and_cache_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    path = request.url.path
    if path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    elif path.endswith((".js", ".css")):
        response.headers.setdefault("Cache-Control", "no-cache")
    elif path.endswith((".svg", ".png", ".woff2")):
        response.headers.setdefault("Cache-Control", "public, max-age=3600")
    return response


RATE_LIMIT_PER_MIN = max(1, int(os.getenv("BACKEND_RATE_LIMIT_PER_MIN", "20")))
CITY_SEARCH_RATE_LIMIT_PER_MIN = max(
    30, int(os.getenv("CITY_SEARCH_RATE_LIMIT_PER_MIN", "90"))
)

_rate_lock = threading.Lock()
_request_times: dict[str, deque[float]] = defaultdict(deque)
_city_search_times: dict[str, deque[float]] = defaultdict(deque)

_OPTIMIZE_CACHE_MAX = 128
_optimize_cache_lock = threading.Lock()
_optimize_cache: OrderedDict[str, tuple[float, dict[str, object]]] = OrderedDict()

CAPTCHA_MESSAGE = (
    "We're sorry for this to ruin experience, but we've to do this to prevent "
    "against attacks or unwanted data exploitation. Captcha will only be asked "
    "for once every 5 searches"
)
_captcha_lock = threading.Lock()
_client_search_counts: dict[str, int] = {}
_captcha_challenges: dict[str, tuple[int, float, str]] = {}


def _reset_rate_limiter() -> None:
    """Clear in-memory rate limit buckets, captcha state, and optimize cache (used by tests)."""
    with _rate_lock:
        _request_times.clear()
        _city_search_times.clear()
    with _optimize_cache_lock:
        _optimize_cache.clear()
    with _captcha_lock:
        _client_search_counts.clear()
        _captcha_challenges.clear()


def _parse_version_tuple(raw: str) -> tuple[int, ...]:
    cleaned = raw.strip().lstrip("vV").split("-", 1)[0]
    parts: list[int] = []
    for piece in cleaned.split("."):
        try:
            parts.append(int(piece))
        except ValueError:
            parts.append(0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def _get_client_ip(request: Request) -> str:
    fwd = (request.headers.get("x-forwarded-for") or "").strip()
    if fwd:
        return fwd.split(",", 1)[0].strip() or "unknown"
    return request.client.host if request.client else "unknown"


def _get_client_key(request: Request, x_device_id: str | None = None) -> str:
    dev = (x_device_id or "").strip()
    if dev:
        return f"dev:{dev[:64]}"
    return f"ip:{_get_client_ip(request)}"


def _enforce_min_app_version(
    request: Request,
    x_app_platform: str | None = None,
    x_app_version: str | None = None,
) -> None:
    """Block outdated Android APKs (e.g. v0.7.0 and older) with HTTP 426 Upgrade Required."""
    platform = (x_app_platform or "").strip().lower()
    version = (x_app_version or "").strip()
    ua = (request.headers.get("user-agent") or "").lower()
    is_android = platform == "android" or "dalvik/" in ua
    min_ver = _parse_version_tuple(MIN_SUPPORTED_APP_VERSION)

    if version:
        if _parse_version_tuple(version) < min_ver:
            raise HTTPException(
                status_code=426,
                detail=(
                    f"Version {version} is no longer supported. "
                    f"Please update to v{MIN_SUPPORTED_APP_VERSION} or newer from GitHub Releases."
                ),
            )
    elif is_android:
        raise HTTPException(
            status_code=426,
            detail=(
                f"Your app version is no longer supported. "
                f"Please download v{MIN_SUPPORTED_APP_VERSION} or newer from GitHub Releases."
            ),
        )


def _prune_rate_buckets(store: dict[str, deque[float]], cutoff: float) -> None:
    if len(store) <= 256:
        return
    stale_keys = [
        ip for ip, q in store.items() if not q or q[-1] < cutoff
    ]
    for ip in stale_keys:
        store.pop(ip, None)


def _check_token(x_app_token: str | None) -> None:
    expected_token = os.getenv("APP_CLIENT_TOKEN", "").strip()
    if expected_token:
        provided = (x_app_token or "").strip()
        if not provided or not secrets.compare_digest(provided, expected_token):
            raise HTTPException(status_code=401, detail="Unauthorized: invalid X-App-Token")


def _enforce_bucket(
    store: dict[str, deque[float]],
    client_ip: str,
    limit: int,
) -> None:
    now = time.monotonic()
    cutoff = now - 60.0
    with _rate_lock:
        _prune_rate_buckets(store, cutoff)
        bucket = store[client_ip]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded ({limit} requests/minute). Please retry shortly.",
            )
        bucket.append(now)


def _verify_client_and_rate_limit(
    request: Request,
    x_app_token: str | None = Header(default=None, alias="X-App-Token"),
) -> None:
    _check_token(x_app_token)
    client_ip = _get_client_ip(request)
    _enforce_bucket(_request_times, client_ip, RATE_LIMIT_PER_MIN)


def _verify_client_and_search_rate_limit(
    request: Request,
    x_app_token: str | None = Header(default=None, alias="X-App-Token"),
) -> None:
    _check_token(x_app_token)
    client_ip = _get_client_ip(request)
    _enforce_bucket(_city_search_times, client_ip, CITY_SEARCH_RATE_LIMIT_PER_MIN)


def _optimize_cache_key(req: "OptimizeRequest") -> str:
    payload = req.model_dump(mode="json")
    payload["origin_city"] = req.origin_city.strip().lower()
    payload["destination_city"] = req.destination_city.strip().lower()
    if req.preferred_classes:
        payload["preferred_classes"] = [
            c.strip().upper() for c in req.preferred_classes if c.strip()
        ]
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _cache_get(key: str) -> dict[str, object] | None:
    if OPTIMIZE_RESPONSE_CACHE_TTL_SECONDS <= 0:
        return None
    now = time.monotonic()
    with _optimize_cache_lock:
        entry = _optimize_cache.get(key)
        if entry is None:
            return None
        expires_at, data = entry
        if expires_at <= now:
            _optimize_cache.pop(key, None)
            return None
        _optimize_cache.move_to_end(key)
        return data


def _cache_set(key: str, data: dict[str, object]) -> None:
    if OPTIMIZE_RESPONSE_CACHE_TTL_SECONDS <= 0:
        return
    expires_at = time.monotonic() + OPTIMIZE_RESPONSE_CACHE_TTL_SECONDS
    with _optimize_cache_lock:
        _optimize_cache[key] = (expires_at, data)
        _optimize_cache.move_to_end(key)
        while len(_optimize_cache) > _OPTIMIZE_CACHE_MAX:
            _optimize_cache.popitem(last=False)


class OptimizeRequest(BaseModel):
    origin_city: str = Field(..., min_length=1, max_length=100)
    destination_city: str = Field(..., min_length=1, max_length=100)
    travel_date: date
    origin_radius_km: float = Field(default=DEFAULT_ORIGIN_RADIUS_KM, ge=1.0, le=500.0)
    dest_radius_km: float = Field(default=DEFAULT_DEST_RADIUS_KM, ge=1.0, le=500.0)
    preference: PreferenceMode = "balanced"
    mode_filter: TransportMode | None = "rail"
    max_budget_inr: float | None = Field(default=None, ge=0.0)
    preferred_classes: list[str] | None = None
    max_classes_per_train: int | None = Field(default=None, ge=1, le=6)
    strict_classes: bool = False
    depart_after: str | None = Field(default=None, max_length=5)
    depart_before: str | None = Field(default=None, max_length=5)
    arrive_after: str | None = Field(default=None, max_length=5)
    arrive_before: str | None = Field(default=None, max_length=5)
    time_filter_strict: bool = False
    prefer_overnight: bool = False
    max_rail_pairs: int = Field(default=MAX_RAIL_PAIRS, ge=1, le=20)
    max_trains_total: int = Field(default=MAX_TRAINS_TOTAL, ge=1, le=40)
    use_mock: bool = False


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/meta")
def meta() -> dict[str, object]:
    """Return non-secret defaults, capability flags, and dataset coverage statistics."""
    hubs = get_hub_provider()
    rail_provider = get_train_provider(force_mock=False)
    flight_provider = get_flight_provider(force_mock=False)
    return {
        "name": "Sukhad Yatra",
        "version": app.version,
        "defaults": {
            "origin_city": DEFAULT_ORIGIN_CITY,
            "destination_city": DEFAULT_DESTINATION_CITY,
            "origin_radius_km": DEFAULT_ORIGIN_RADIUS_KM,
            "dest_radius_km": DEFAULT_DEST_RADIUS_KM,
            "transfer_rate_per_km": LOCAL_TRANSFER_RATE_PER_KM,
            "train_booking_window_days": TRAIN_BOOKING_WINDOW_DAYS,
            "flight_booking_window_days": FLIGHT_BOOKING_WINDOW_DAYS,
        },
        "capabilities": {
            "curated_cities": len(hubs.load_cities()),
            "curated_hubs": len(hubs.load_hubs()),
            "railway_stations": hubs.station_count(),
            "remote_geocoding": hubs.remote_geocoding_enabled(),
            "auth_required": bool(os.getenv("APP_CLIENT_TOKEN", "").strip()),
            "mock_default": use_mock_providers(),
            "live_rail_ready": bool(
                not hasattr(rail_provider, "api_ready") or rail_provider.api_ready()
            ),
            "live_flight_ready": bool(
                not hasattr(flight_provider, "api_ready") or flight_provider.api_ready()
            ),
        },
    }


@app.get("/api/cities", dependencies=[Depends(_verify_client_and_rate_limit)])
def list_cities() -> dict[str, list[str]]:
    cities = sorted(c.name for c in get_hub_provider().load_cities())
    return {"cities": cities}


@app.get("/api/cities/search", dependencies=[Depends(_verify_client_and_search_rate_limit)])
def search_cities(
    q: str = Query(default="", max_length=100),
    limit: int = Query(default=12, ge=1, le=30),
    remote: Literal["auto", "always", "never"] = Query(default="auto"),
) -> dict[str, object]:
    """Autocomplete across curated cities, 8,100+ railways.db stations, and live OSM geocoding."""
    results = get_hub_provider().search_cities(q, limit=limit, include_remote=remote)
    return {
        "query": q,
        "count": len(results),
        "results": [r.model_dump() for r in results],
    }


@app.get("/api/hubs/nearby", dependencies=[Depends(_verify_client_and_search_rate_limit)])
def nearby_hubs(
    origin: str = Query(default="", max_length=100),
    dest: str = Query(default="", max_length=100),
    origin_radius_km: float = Query(default=DEFAULT_ORIGIN_RADIUS_KM, ge=1.0, le=500.0),
    dest_radius_km: float = Query(default=DEFAULT_DEST_RADIUS_KM, ge=1.0, le=500.0),
) -> dict[str, object]:
    """Resolve origin/destination cities and preview included/excluded transit hubs on the map."""
    hubs_dir = get_hub_provider()
    all_hubs = hubs_dir.load_hubs()
    out: dict[str, object] = {
        "origin": None,
        "dest": None,
        "corridor_km": None,
        "included_origin_hubs": [],
        "excluded_origin_hubs": [],
        "included_dest_hubs": [],
        "excluded_dest_hubs": [],
    }

    origin_loc = None
    dest_loc = None

    if origin.strip():
        try:
            origin_loc = hubs_dir.resolve_city(origin.strip())
            o_coords = (origin_loc.latitude, origin_loc.longitude)
            inc_o, exc_o = filter_hubs_within_radius(
                o_coords, all_hubs, origin_radius_km, side="origin"
            )
            if not any(h.mode == "rail" and (h.distance_from_origin_km or 999.0) <= 20.0 for h in inc_o):
                existing = {h.code for h in all_hubs}
                for h in hubs_dir.nearby_db_rail_hubs(o_coords, origin_radius_km, existing, min_trains=4, limit=4):
                    dist = round(haversine_km(o_coords, (h.latitude, h.longitude)), 1)
                    inc_o.append(h.model_copy(update={"distance_from_origin_km": dist}))
                inc_o.sort(key=lambda h: h.distance_from_origin_km or 0.0)
            out["origin"] = origin_loc.model_dump()
            out["included_origin_hubs"] = [h.model_dump() for h in inc_o]
            out["excluded_origin_hubs"] = [h.model_dump() for h in exc_o[:10]]
        except ValueError as exc:
            out["origin_error"] = _redact_secrets(str(exc))

    if dest.strip():
        try:
            dest_loc = hubs_dir.resolve_city(dest.strip())
            d_coords = (dest_loc.latitude, dest_loc.longitude)
            inc_d, exc_d = filter_hubs_within_radius(
                d_coords, all_hubs, dest_radius_km, side="destination"
            )
            if not any(h.mode == "rail" and (h.distance_from_destination_km or 999.0) <= 20.0 for h in inc_d):
                existing = {h.code for h in all_hubs}
                for h in hubs_dir.nearby_db_rail_hubs(d_coords, dest_radius_km, existing, min_trains=4, limit=4):
                    dist = round(haversine_km(d_coords, (h.latitude, h.longitude)), 1)
                    inc_d.append(h.model_copy(update={"distance_from_destination_km": dist}))
                inc_d.sort(key=lambda h: h.distance_from_destination_km or 0.0)
            out["dest"] = dest_loc.model_dump()
            out["included_dest_hubs"] = [h.model_dump() for h in inc_d]
            out["excluded_dest_hubs"] = [h.model_dump() for h in exc_d[:10]]
        except ValueError as exc:
            out["dest_error"] = _redact_secrets(str(exc))

    if origin_loc is not None and dest_loc is not None:
        out["corridor_km"] = round(
            haversine_km(
                (origin_loc.latitude, origin_loc.longitude),
                (dest_loc.latitude, dest_loc.longitude),
            ),
            1,
        )
    return out


class CaptchaVerifyRequest(BaseModel):
    challenge_id: str = Field(..., min_length=4, max_length=128)
    answer: str = Field(..., min_length=1, max_length=16)


@app.get("/api/captcha")
def get_captcha_challenge(
    request: Request,
    x_device_id: str | None = Header(default=None, alias="X-Device-Id"),
) -> dict[str, str]:
    client_key = _get_client_key(request, x_device_id)
    now = time.monotonic()
    with _captcha_lock:
        stale = [cid for cid, (_, exp, _) in _captcha_challenges.items() if exp <= now]
        for cid in stale:
            _captcha_challenges.pop(cid, None)
        a = random.randint(3, 18)
        b = random.randint(2, 12)
        if random.random() < 0.5 and a > b:
            question = f"{a} − {b} = ?"
            expected = a - b
        else:
            question = f"{a} + {b} = ?"
            expected = a + b
        cid = secrets.token_urlsafe(16)
        _captcha_challenges[cid] = (expected, now + CAPTCHA_TTL_SECONDS, client_key)
    return {
        "challenge_id": cid,
        "question": question,
        "message": CAPTCHA_MESSAGE,
    }


@app.post("/api/captcha/verify")
def verify_captcha_challenge(
    body: CaptchaVerifyRequest,
    request: Request,
    x_device_id: str | None = Header(default=None, alias="X-Device-Id"),
) -> dict[str, object]:
    client_key = _get_client_key(request, x_device_id)
    now = time.monotonic()
    try:
        user_val = int(body.answer.strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Please enter a valid number.") from exc

    with _captcha_lock:
        entry = _captcha_challenges.pop(body.challenge_id.strip(), None)
        if entry is None:
            raise HTTPException(status_code=400, detail="Captcha expired or already used. Please refresh.")
        expected, expires_at, issued_for = entry
        if expires_at <= now or issued_for != client_key:
            raise HTTPException(status_code=400, detail="Captcha expired. Please try again.")
        if user_val != expected:
            raise HTTPException(status_code=400, detail="Incorrect answer. Please try again.")
        _client_search_counts[client_key] = 0
    return {"verified": True, "searches_granted": CAPTCHA_INTERVAL_SEARCHES}


@app.post("/api/optimize", dependencies=[Depends(_verify_client_and_rate_limit)])
def optimize_endpoint(
    req: OptimizeRequest,
    request: Request,
    response: Response,
    x_app_platform: str | None = Header(default=None, alias="X-App-Platform"),
    x_app_version: str | None = Header(default=None, alias="X-App-Version"),
    x_device_id: str | None = Header(default=None, alias="X-Device-Id"),
) -> dict[str, object]:
    _enforce_min_app_version(request, x_app_platform=x_app_platform, x_app_version=x_app_version)

    cache_key = _optimize_cache_key(req)
    cached_payload = _cache_get(cache_key)
    if cached_payload is not None:
        response.headers["X-Cache"] = "HIT"
        return cached_payload

    client_key = _get_client_key(request, x_device_id)
    if CAPTCHA_ENABLED and not req.use_mock:
        with _captcha_lock:
            used = _client_search_counts.get(client_key, 0)
            if used >= CAPTCHA_INTERVAL_SEARCHES:
                raise HTTPException(status_code=428, detail=CAPTCHA_MESSAGE)

    pref_classes = (
        tuple(c.strip().upper() for c in req.preferred_classes if c.strip())
        if req.preferred_classes
        else None
    )
    try:
        result = optimize_routes(
            origin_city=req.origin_city.strip(),
            destination_city=req.destination_city.strip(),
            travel_date=req.travel_date,
            origin_radius_km=req.origin_radius_km,
            dest_radius_km=req.dest_radius_km,
            preference=req.preference,
            mode_filter=req.mode_filter,
            max_budget_inr=req.max_budget_inr,
            max_rail_pairs=req.max_rail_pairs,
            max_trains_total=req.max_trains_total,
            preferred_classes=pref_classes,
            max_classes_per_train=req.max_classes_per_train,
            strict_classes=req.strict_classes,
            depart_after=req.depart_after,
            depart_before=req.depart_before,
            arrive_after=req.arrive_after,
            arrive_before=req.arrive_before,
            time_filter_strict=req.time_filter_strict,
            prefer_overnight=req.prefer_overnight,
            train_provider=get_train_provider(force_mock=req.use_mock),
            flight_provider=get_flight_provider(force_mock=req.use_mock),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_redact_secrets(str(exc))) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=_redact_secrets(str(exc))) from exc
    except Exception as exc:
        logger.exception("Unhandled error in /api/optimize")
        safe_msg = _redact_secrets(f"{type(exc).__name__}: {exc}")
        raise HTTPException(status_code=500, detail=safe_msg) from exc

    payload = result.model_dump(mode="json")
    if CAPTCHA_ENABLED and not req.use_mock:
        with _captcha_lock:
            _client_search_counts[client_key] = _client_search_counts.get(client_key, 0) + 1
    if result.routes:
        _cache_set(cache_key, payload)
        response.headers["X-Cache"] = "MISS"
    else:
        response.headers["X-Cache"] = "BYPASS"
    return payload


# Serve the redesigned Sukhad Yatra web app from web/ when present
_WEB_ROOT = Path(WEB_DIR)
_ROOT_INDEX = _WEB_ROOT.parent / "index.html"
if _WEB_ROOT.is_dir():
    def _index_file() -> Path:
        return _ROOT_INDEX if _ROOT_INDEX.is_file() else _WEB_ROOT / "index.html"

    @app.get("/", include_in_schema=False)
    def serve_index() -> FileResponse:
        return FileResponse(_index_file())

    @app.get("/manifest.json", include_in_schema=False)
    def serve_manifest() -> FileResponse:
        return FileResponse(_WEB_ROOT / "manifest.json", media_type="application/manifest+json")

    @app.get("/sw.js", include_in_schema=False)
    def serve_sw() -> FileResponse:
        return FileResponse(
            _WEB_ROOT / "sw.js",
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/icon.svg", include_in_schema=False)
    def serve_icon() -> FileResponse:
        return FileResponse(_WEB_ROOT / "icon.svg", media_type="image/svg+xml")

    app.mount("/static", StaticFiles(directory=str(_WEB_ROOT)), name="static")
    app.mount("/web", StaticFiles(directory=str(_WEB_ROOT)), name="web")

    @app.get("/{asset_name}", include_in_schema=False)
    def serve_spa_or_root_asset(asset_name: str) -> Response:
        candidate = (_WEB_ROOT / asset_name).resolve()
        if (
            candidate.is_file()
            and candidate.parent == _WEB_ROOT.resolve()
            and not asset_name.startswith(".")
        ):
            return FileResponse(candidate)
        if asset_name.startswith("api/"):
            return JSONResponse({"detail": "Not found"}, status_code=404)
        return FileResponse(_index_file())

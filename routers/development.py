"""One explicit property check. GET never calls Viking; saved evidence survives imports.

Activation requires a server-side key and explicit enablement.
The owner confirmed indefinite retention/reuse with the provider on 19 Dec 2026.
No refresh/retry loop, pipeline hook, expiry-triggered purchase or bulk endpoint.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
import threading

import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from addresses import address_key
from data_quality import nz_coordinates
from db import get_db
from models import DevelopmentCheck, ImportBatch, PropertyForSale
from routers.properties import _hide_bad_data
from security import require_active

router = APIRouter(prefix="/api/development", tags=["development"], dependencies=[Depends(require_active)])
_LOCAL_RESERVATION = threading.Lock()
SOURCE = "https://api.vikingatlas.nz/v1/parcel-check"
NOTICE = "Preliminary planning aid only. Not for excavation. Lodge beforeUdig.co.nz before digging. Connection capacity and council consent are not confirmed."


def _now():
    return datetime.now(timezone.utc)


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _setting_number(name):
    try:
        return max(0, int(os.getenv(name, "0")))
    except ValueError:
        return 0


def _enabled():
    return bool(os.getenv("VIKING_ATLAS_API_KEY", "").strip()
                and os.getenv("VIKING_ATLAS_ENABLED") == "true"
                and _setting_number("VIKING_ATLAS_MONTHLY_LIMIT") > 0)


def _property(db, property_id):
    p = (_hide_bad_data(db.query(PropertyForSale))
         .join(ImportBatch, ImportBatch.id == PropertyForSale.import_batch_id)
         .filter(PropertyForSale.id == property_id, ImportBatch.batch_type == "for_sale",
                 ImportBatch.status == "published", ImportBatch.is_active.is_(True)).first())
    if p is None:
        raise HTTPException(404, "Listing not found")
    return p


def _identity(p):
    # Keep units separate; never use a portal slug (these get recycled).
    if not p.address or not p.suburb or not nz_coordinates(p.latitude, p.longitude):
        return None
    raw = f"viking-v1|{p.region}|{address_key(p.address, p.suburb)}|{p.latitude:.7f}|{p.longitude:.7f}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _in_ring(ring, lat, lng):
    inside = False
    for a, b in zip(ring, ring[1:] + ring[:1]):
        x1, y1 = a[:2]
        x2, y2 = b[:2]
        if (y1 > lat) != (y2 > lat) and lng < (x2-x1) * (lat-y1) / (y2-y1) + x1:
            inside = not inside
    return inside


def _parcel_polygon(payload, lat, lng):
    for feature in payload.get("geojson", {}).get("features", []):
        geometry = feature.get("geometry") or {}
        polygons = [geometry.get("coordinates", [])] if geometry.get("type") == "Polygon" else geometry.get("coordinates", []) if geometry.get("type") == "MultiPolygon" else []
        for polygon in polygons:
            if polygon and _in_ring(polygon[0], lat, lng) and not any(_in_ring(hole, lat, lng) for hole in polygon[1:]):
                return polygon[0]
    return None


def _lookup(db, p, key):
    row = db.query(DevelopmentCheck).filter_by(identity_key=key).first()
    if row:
        return row
    # Same provider query at the same point: share even the pending reservation.
    row = db.query(DevelopmentCheck).filter_by(latitude=p.latitude, longitude=p.longitude).first()
    if row:
        return row
    # A new listing/pin inside an already-saved parcel reuses that parcel's data.
    candidates = db.query(DevelopmentCheck).filter(
        DevelopmentCheck.status == "completed", DevelopmentCheck.min_lat <= p.latitude,
        DevelopmentCheck.max_lat >= p.latitude, DevelopmentCheck.min_lng <= p.longitude,
        DevelopmentCheck.max_lng >= p.longitude).all()
    for row in candidates:
        if row.payload_json and _parcel_polygon(json.loads(row.payload_json), p.latitude, p.longitude):
            return row
    return None


def _view(row, available):
    if row is None:
        return {"status": "not_checked", "available": available, "result": None, "notice": NOTICE}
    expired = row.status == "completed" and row.retain_until is not None and _utc(row.retain_until) <= _now()
    return {"status": "expired" if expired else row.status, "available": available,
            "saved_at": row.saved_at, "retain_until": row.retain_until,
            "parcel_id": row.parcel_id, "error_code": row.error_code,
            "result": json.loads(row.payload_json) if row.payload_json and not expired else None,
            "notice": NOTICE}


@router.get("/{property_id}")
def saved_check(property_id: int, db: Session = Depends(get_db)):
    p = _property(db, property_id)
    key = _identity(p)
    row = _lookup(db, p, key) if key else None
    return _view(row, _enabled() and key is not None)


def _fetch(lat, lng):
    # Fixed vendor host, server-held secret, no retries or optional paid add-ons.
    with httpx.Client(timeout=httpx.Timeout(25, connect=5), follow_redirects=False) as client:
        with client.stream("GET", SOURCE, headers={"X-API-Key": os.environ["VIKING_ATLAS_API_KEY"].strip()},
                           params={"lat": lat, "lng": lng, "radius_m": 150,
                                   "include_geojson": "true", "include_zoning": "false", "include_rates": "false"}) as response:
            if response.status_code != 200:
                raise ValueError(f"provider_http_{response.status_code}")
            chunks, size = [], 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > 4_000_000:
                    raise ValueError("provider_response_too_large")
                chunks.append(chunk)
    return json.loads(b"".join(chunks))


def _validate(payload, lat, lng):
    if not isinstance(payload, dict) or payload.get("ok") is not True or payload.get("demo_fallback"):
        raise ValueError("provider_incomplete")
    query = payload.get("query") or {}
    try:
        if abs(float(query["lat"]) - lat) > .00001 or abs(float(query.get("lng", query.get("lon"))) - lng) > .00001:
            raise ValueError("provider_location_mismatch")
    except (KeyError, TypeError):
        raise ValueError("provider_location_mismatch") from None
    parcel = payload.get("parcel")
    if not isinstance(parcel, dict) or not isinstance(parcel.get("found"), bool):
        raise ValueError("provider_incomplete")
    if parcel["found"] and (not parcel.get("linz_id") or not isinstance(payload.get("subdivision_summary"), dict)):
        raise ValueError("provider_incomplete")
    geo = payload.get("geojson")
    if not isinstance(geo, dict) or geo.get("type") != "FeatureCollection" or not isinstance(geo.get("features"), list):
        raise ValueError("provider_missing_geometry")
    if len(geo["features"]) > 10000:
        raise ValueError("provider_response_too_large")
    def coordinates(value):
        if not isinstance(value, list):
            return False
        if value and isinstance(value[0], (int, float)):
            return len(value) >= 2 and all(isinstance(x, (int, float)) and math.isfinite(x) for x in value) and nz_coordinates(value[1], value[0])
        return all(coordinates(x) for x in value)
    for feature in geo["features"]:
        if not isinstance(feature, dict) or feature.get("type") != "Feature":
            raise ValueError("provider_invalid_geometry")
        geometry = feature.get("geometry") or {}
        if geometry.get("type") not in ("Polygon", "MultiPolygon", "LineString", "MultiLineString", "Point", "MultiPoint") or not coordinates(geometry.get("coordinates")):
            raise ValueError("provider_invalid_geometry")
    if parcel["found"] and not _parcel_polygon(payload, lat, lng):
        raise ValueError("provider_parcel_location_mismatch")
    # Preserve publisher attribution, warnings and dates; never blend with pricing facts.
    allowed = ("ok", "query", "parcel", "council", "subdivision_summary", "pipes_crossing_parcel",
               "nearest_mains", "nearest_hydrant", "boundary_connections", "geojson", "warnings",
               "limitations", "attribution", "disclaimer")
    return {key: payload[key] for key in allowed if key in payload}


@router.post("/{property_id}/check")
def request_check(property_id: int, db: Session = Depends(get_db)):
    p = _property(db, property_id)
    key = _identity(p)
    if key is None:
        raise HTTPException(409, "A verified listing location is needed for a development check.")
    # Serialize only the durable reservation, not the network call. The pending
    # row survives disconnects/restarts; a second viewer never buys the same job.
    with _LOCAL_RESERVATION:
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SELECT pg_advisory_xact_lock(hashtext('apex:viking:reservation'))"))
        row = _lookup(db, p, key)
        if row:
            return _view(row, _enabled())
        if not _enabled():
            raise HTTPException(409, "Development checks are not connected yet.")
        now = _now()
        used = db.query(func.count(DevelopmentCheck.id)).filter(DevelopmentCheck.requested_at >= now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)).scalar()
        if used >= _setting_number("VIKING_ATLAS_MONTHLY_LIMIT"):
            raise HTTPException(429, "The development-check allowance has been reached. Saved checks remain available.")
        lat, lng = p.latitude, p.longitude
        row = DevelopmentCheck(identity_key=key, address=p.address, suburb=p.suburb,
            latitude=lat, longitude=lng, status="pending", requested_at=now)
        db.add(row)
        db.commit()
        row_id = row.id
    try:
        payload = _validate(_fetch(lat, lng), lat, lng)
        encoded = json.dumps(payload, allow_nan=False)
    except (httpx.HTTPError, ValueError, TypeError, OverflowError):
        row = db.get(DevelopmentCheck, row_id)
        row.status = "failed"
        row.error_code = "provider_check_incomplete"
        db.commit()
        # No automatic retries; an unknown network outcome may already be billed.
        return _view(row, _enabled())
    row = db.get(DevelopmentCheck, row_id)
    row.status = "completed"
    row.saved_at = _now()
    row.retain_until = None  # Provider retention permission confirmed by the owner; no paid auto-refresh.
    row.parcel_id = str(payload["parcel"]["linz_id"]) if payload["parcel"].get("linz_id") else None
    ring = _parcel_polygon(payload, lat, lng)
    if ring:
        row.min_lat, row.max_lat = min(x[1] for x in ring), max(x[1] for x in ring)
        row.min_lng, row.max_lng = min(x[0] for x in ring), max(x[0] for x in ring)
    row.payload_json = encoded
    db.commit()
    return _view(row, _enabled())
